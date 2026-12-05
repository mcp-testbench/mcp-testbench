"""Classify the difference between two snapshots.

Severity model:

- ``breaking``     -- an existing, valid interaction can now fail or a
  consumer can receive something outside the old contract.
- ``non-breaking`` -- purely additive / widening for the relevant side.
- ``routing``      -- no call breaks, but an agent's behaviour may change:
  description changes and annotation-hint flips (e.g. ``destructiveHint``
  false -> true). Reported separately, never silently lumped in.
- ``cosmetic``     -- presentation only: ``title`` changes.

Deep, direction-aware schema diff (v0.2)
----------------------------------------
Tool input and output schemas are diffed recursively, with local ``$ref``
pointers (``#/$defs/...``, ``#/definitions/...``,
``#/components/schemas/...``) resolved against the schema document they
appear in. Subjects use dotted paths, e.g. ``tool echo.input.config.timeout``.

Direction matters, so input and output schemas use opposite rules where
the contract is asymmetric:

===================  ======================  ======================
change               input schema            output schema
===================  ======================  ======================
property removed     breaking                breaking
property added       breaking if required,   non-breaking
                     else non-breaking
property required    became required:        became required:
                     breaking                non-breaking (a guarantee
                                              was added); no longer
                                              required: breaking
type narrowed        breaking                non-breaking
type widened         non-breaking            breaking
enum values removed  breaking                non-breaking
enum values added    non-breaking            breaking
constraints tightened breaking               non-breaking
constraints loosened non-breaking            breaking
===================  ======================  ======================

Prompt arguments are diffed with input direction. Resource ``mimeType``
changes are breaking.
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_DEPTH = 24


@dataclass
class Change:
    severity: str  # "breaking" | "non-breaking" | "routing" | "cosmetic"
    kind: str
    subject: str
    detail: str = ""

    def __str__(self):
        base = f"{self.severity}: {self.kind} {self.subject}"
        return f"{base} -- {self.detail}" if self.detail else base


def has_breaking(changes):
    return any(c.severity == "breaking" for c in changes)


# -- $ref resolution --------------------------------------------------------


def _resolve(node, root, seen=None):
    """Follow a chain of local ``$ref`` pointers. Returns (node, root)."""
    seen = seen if seen is not None else set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen:
            return node, root
        seen.add(ref)
        target = root
        ok = True
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and part in target:
                target = target[part]
            else:
                ok = False
                break
        if not ok or not isinstance(target, dict):
            return node, root
        # Sibling keys next to $ref (JSON Schema 2020-12) win over the target.
        merged = dict(target)
        for key, value in node.items():
            if key != "$ref":
                merged[key] = value
        node = merged
    return node, root


def _type_set(prop):
    t = (prop or {}).get("type")
    if t is None:
        return None
    if isinstance(t, list):
        return frozenset(t)
    return frozenset([t])


def _type_relation(old_t, new_t):
    """'widened' | 'narrowed' | 'changed' | None (equal)."""
    if old_t is None or new_t is None or old_t == new_t:
        if old_t == new_t:
            return None
        return "changed" if (old_t is not None and new_t is not None) else "changed"
    if new_t > old_t:
        return "widened"
    if new_t < old_t:
        return "narrowed"
    # integer -> number is the classic numeric widening (and its reverse).
    if old_t == frozenset(["integer"]) and new_t == frozenset(["number"]):
        return "widened"
    if old_t == frozenset(["number"]) and new_t == frozenset(["integer"]):
        return "narrowed"
    return "changed"


def _sev_for_direction(direction, widened):
    """Severity when a value space widens (True) or narrows (False).

    Input: callers send values, so widening is safe, narrowing breaks.
    Output: consumers receive values, so widening breaks, narrowing is safe.
    """
    if direction == "input":
        return "non-breaking" if widened else "breaking"
    return "breaking" if widened else "non-breaking"


_CONSTRAINT_KEYS = (
    # key, direction-of-tightening when the value increases
    ("minimum", "up"),
    ("exclusiveMinimum", "up"),
    ("minLength", "up"),
    ("minItems", "up"),
    ("minProperties", "up"),
    ("maximum", "down"),
    ("exclusiveMaximum", "down"),
    ("maxLength", "down"),
    ("maxItems", "down"),
    ("maxProperties", "down"),
)


def _diff_constraints(subject, old, new, changes, direction):
    for key, up_means in _CONSTRAINT_KEYS:
        old_v, new_v = old.get(key), new.get(key)
        if old_v == new_v:
            continue
        if old_v is None and new_v is None:
            continue
        if old_v is None:
            tightened = True  # a constraint appeared where none was
        elif new_v is None:
            tightened = False  # a constraint disappeared
        elif isinstance(old_v, (int, float)) and isinstance(new_v, (int, float)):
            tightened = (new_v > old_v) if up_means == "up" else (new_v < old_v)
            if new_v == old_v:
                continue
        else:
            continue
        sev = _sev_for_direction(direction, widened=not tightened)
        kind = "constraint-tightened" if tightened else "constraint-loosened"
        changes.append(Change(sev, kind, subject, f"{key}: {old_v} -> {new_v}"))
    old_p, new_p = old.get("pattern"), new.get("pattern")
    if old_p != new_p:
        tightened = new_p is not None
        sev = _sev_for_direction(direction, widened=not tightened)
        kind = "constraint-tightened" if tightened else "constraint-loosened"
        changes.append(Change(sev, kind, subject, f"pattern: {old_p!r} -> {new_p!r}"))
    old_m, new_m = old.get("multipleOf"), new.get("multipleOf")
    if old_m != new_m:
        tightened = new_m is not None and (old_m is None or new_m != old_m)
        sev = _sev_for_direction(direction, widened=not tightened)
        changes.append(
            Change(sev, "constraint-tightened" if tightened else "constraint-loosened",
                   subject, f"multipleOf: {old_m} -> {new_m}")
        )


def _diff_schema_node(subject, old, new, changes, direction, root_old, root_new, depth=0):
    if depth > MAX_DEPTH or not isinstance(old, dict) or not isinstance(new, dict):
        return
    old, _ = _resolve(old, root_old)
    new, _ = _resolve(new, root_new)
    if not isinstance(old, dict) or not isinstance(new, dict):
        return

    # type (direction-aware widening/narrowing)
    relation = _type_relation(_type_set(old), _type_set(new))
    if relation in ("widened", "narrowed"):
        sev = _sev_for_direction(direction, widened=(relation == "widened"))
        changes.append(
            Change(sev, "parameter-type-changed", subject,
                   f"{sorted(_type_set(old) or [])} -> {sorted(_type_set(new) or [])} ({relation})")
        )
    elif relation == "changed":
        changes.append(
            Change("breaking", "parameter-type-changed", subject,
                   f"{sorted(_type_set(old) or [])} -> {sorted(_type_set(new) or [])}")
        )

    # format
    if old.get("format") != new.get("format") and (
        old.get("format") is not None or new.get("format") is not None
    ):
        changes.append(
            Change("breaking", "format-changed", subject,
                   f"{old.get('format')} -> {new.get('format')}")
        )

    # enum (direction-aware)
    old_e, new_e = old.get("enum"), new.get("enum")
    if old_e is not None and new_e is not None:
        removed = [v for v in old_e if v not in new_e]
        added = [v for v in new_e if v not in old_e]
        if removed:
            sev = _sev_for_direction(direction, widened=False)
            changes.append(Change(sev, "enum-values-removed", subject, str(removed)))
        if added:
            sev = _sev_for_direction(direction, widened=True)
            changes.append(Change(sev, "enum-values-added", subject, str(added)))
    elif old_e is not None and new_e is None:
        sev = _sev_for_direction(direction, widened=True)
        changes.append(Change(sev, "enum-removed", subject, "enum constraint dropped"))
    elif old_e is None and new_e is not None:
        sev = _sev_for_direction(direction, widened=False)
        changes.append(Change(sev, "enum-added", subject, "enum constraint added"))

    # additionalProperties tightening / loosening
    old_ap = old.get("additionalProperties", True)
    new_ap = new.get("additionalProperties", True)
    if old_ap != new_ap:
        # Going from open (True / absent) to closed (False / a schema) tightens.
        tightened = (old_ap is True) and (new_ap is not True)
        loosened = (new_ap is True) and (old_ap is not True)
        if tightened or loosened:
            sev = _sev_for_direction(direction, widened=loosened)
            kind = "additional-properties-tightened" if tightened else "additional-properties-loosened"
            changes.append(Change(sev, kind, subject, f"{old_ap} -> {new_ap}"))

    _diff_constraints(subject, old, new, changes, direction)

    # object properties, recursively
    old_props = old.get("properties", {}) or {}
    new_props = new.get("properties", {}) or {}
    old_req = set(old.get("required", []) or [])
    new_req = set(new.get("required", []) or [])
    for name in sorted(old_props.keys() - new_props.keys()):
        changes.append(Change("breaking", "parameter-removed", f"{subject}.{name}"))
    for name in sorted(new_props.keys() - old_props.keys()):
        if direction == "input" and name in new_req:
            changes.append(Change("breaking", "required-parameter-added", f"{subject}.{name}"))
        else:
            changes.append(Change("non-breaking", "optional-parameter-added", f"{subject}.{name}"))
    for name in sorted(old_props.keys() & new_props.keys()):
        if name in new_req and name not in old_req:
            if direction == "input":
                changes.append(Change("breaking", "parameter-became-required", f"{subject}.{name}"))
            else:
                changes.append(
                    Change("non-breaking", "output-field-became-required", f"{subject}.{name}",
                           "consumers are now guaranteed this field")
                )
        elif name in old_req and name not in new_req:
            if direction == "input":
                changes.append(Change("non-breaking", "parameter-no-longer-required", f"{subject}.{name}"))
            else:
                changes.append(
                    Change("breaking", "output-field-no-longer-required", f"{subject}.{name}",
                           "consumers can no longer rely on this field")
                )
        _diff_schema_node(
            f"{subject}.{name}", old_props[name], new_props[name], changes,
            direction, root_old, root_new, depth + 1,
        )

    # array items, recursively
    if isinstance(old.get("items"), dict) and isinstance(new.get("items"), dict):
        _diff_schema_node(
            f"{subject}[]", old["items"], new["items"], changes,
            direction, root_old, root_new, depth + 1,
        )


def _diff_schema(subject, old, new, changes, direction="input"):
    old = old or {}
    new = new or {}
    _diff_schema_node(subject, old, new, changes, direction, old, new)


# -- entity-level diff ------------------------------------------------------

_ANNOTATION_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def _diff_named(old_items, new_items, key, label, changes, diff_body):
    old_by = {i.get(key): i for i in old_items}
    new_by = {i.get(key): i for i in new_items}
    for name in sorted(old_by.keys() - new_by.keys(), key=str):
        changes.append(Change("breaking", f"{label}-removed", str(name)))
    for name in sorted(new_by.keys() - old_by.keys(), key=str):
        changes.append(Change("non-breaking", f"{label}-added", str(name)))
    for name in sorted(old_by.keys() & new_by.keys(), key=str):
        diff_body(name, old_by[name], new_by[name], changes)


def _diff_tool(name, old, new, changes):
    subject = f"tool {name}"
    if old.get("description") != new.get("description"):
        changes.append(Change("routing", "description-changed", subject))
    if old.get("title") != new.get("title"):
        changes.append(Change("cosmetic", "title-changed", subject))
    old_ann = old.get("annotations") or {}
    new_ann = new.get("annotations") or {}
    for hint in _ANNOTATION_HINTS:
        if old_ann.get(hint) != new_ann.get(hint):
            changes.append(
                Change(
                    "routing",
                    "annotation-hint-changed",
                    subject,
                    f"{hint}: {old_ann.get(hint)} -> {new_ann.get(hint)}",
                )
            )
    _diff_schema(f"{subject}.input", old.get("inputSchema"), new.get("inputSchema"),
                 changes, direction="input")
    old_out, new_out = old.get("outputSchema"), new.get("outputSchema")
    if old_out and not new_out:
        changes.append(Change("breaking", "output-schema-removed", subject))
    elif new_out and not old_out:
        changes.append(Change("non-breaking", "output-schema-added", subject))
    elif old_out and new_out:
        _diff_schema(f"{subject}.output", old_out, new_out, changes, direction="output")


def _diff_prompt(name, old, new, changes):
    subject = f"prompt {name}"
    if old.get("description") != new.get("description"):
        changes.append(Change("routing", "description-changed", subject))
    if old.get("title") != new.get("title"):
        changes.append(Change("cosmetic", "title-changed", subject))
    old_args = {a.get("name"): a for a in old.get("arguments", []) or []}
    new_args = {a.get("name"): a for a in new.get("arguments", []) or []}
    for arg in sorted(old_args.keys() - new_args.keys(), key=str):
        changes.append(Change("breaking", "prompt-argument-removed", f"{subject}.{arg}"))
    for arg in sorted(new_args.keys() - old_args.keys(), key=str):
        if new_args[arg].get("required"):
            changes.append(Change("breaking", "prompt-required-argument-added", f"{subject}.{arg}"))
        else:
            changes.append(Change("non-breaking", "prompt-argument-added", f"{subject}.{arg}"))
    for arg in sorted(old_args.keys() & new_args.keys(), key=str):
        if new_args[arg].get("required") and not old_args[arg].get("required"):
            changes.append(
                Change("breaking", "prompt-argument-became-required", f"{subject}.{arg}")
            )
        elif old_args[arg].get("required") and not new_args[arg].get("required"):
            changes.append(
                Change("non-breaking", "prompt-argument-no-longer-required", f"{subject}.{arg}")
            )
        if old_args[arg].get("description") != new_args[arg].get("description"):
            changes.append(Change("routing", "description-changed", f"{subject}.{arg}"))


def _diff_resource(uri, old, new, changes):
    subject = f"resource {uri}"
    if old.get("description") != new.get("description"):
        changes.append(Change("routing", "description-changed", subject))
    if old.get("title") != new.get("title") or old.get("name") != new.get("name"):
        changes.append(Change("cosmetic", "title-changed", subject))
    if old.get("mimeType") != new.get("mimeType"):
        changes.append(
            Change(
                "breaking",
                "resource-mimetype-changed",
                subject,
                f"{old.get('mimeType')} -> {new.get('mimeType')}",
            )
        )


def diff_snapshots(old, new):
    changes = []
    _diff_named(old.get("tools", []), new.get("tools", []), "name", "tool", changes, _diff_tool)
    _diff_named(
        old.get("prompts", []), new.get("prompts", []), "name", "prompt", changes, _diff_prompt
    )
    _diff_named(
        old.get("resources", []),
        new.get("resources", []),
        "uri",
        "resource",
        changes,
        _diff_resource,
    )
    return changes
