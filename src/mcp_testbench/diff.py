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

Composition diff (anyOf / oneOf / allOf)
----------------------------------------
Composition keywords are diffed branch by branch. Branches are matched
between old and new by a deterministic three-pass matcher (see
``_match_branches``): exact resolved content, then a strong key (``$ref``
target, then ``title``), then structural similarity. Matched branches are
diffed recursively with this same engine, under a subject that names the
branch, e.g. ``tool echo.input.anyOf[ref=Config].timeout``.

A union branch (``anyOf`` / ``oneOf``) is a widening / narrowing of the
value space, exactly like an enum, so severities reuse the enum rule:

=====================  ======================  ======================
composition change     input schema            output schema
=====================  ======================  ======================
anyOf/oneOf branch     breaking                non-breaking
removed (narrowing)
anyOf/oneOf branch     non-breaking            breaking
added (widening)
allOf subschema added  breaking                non-breaking
(new constraint)
allOf subschema        non-breaking            breaking
removed (constraint
dropped)
=====================  ======================  ======================

If no branch on one side matches any branch on the other and the branch
sets differ, the composition is reported as a single breaking
``composition-replaced`` finding instead of a pile of add/remove noise:
nothing about the old value space can be proven to survive.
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

    # composition keywords, branch by branch
    _diff_composition(subject, old, new, changes, direction, root_old, root_new, depth)


# -- composition (anyOf / oneOf / allOf) ------------------------------------

_COMPOSITION_KEYWORDS = ("anyOf", "oneOf", "allOf")

# Minimum structural-similarity score for the third matching pass. A
# shared ``type`` alone scores 1.0; property overlap adds up to 2.0.
BRANCH_MATCH_THRESHOLD = 1.0


def _canonical(node):
    import json

    return json.dumps(node, sort_keys=True, default=str)


def _branch_label(raw, resolved, index):
    """Human label for a branch: its $ref target name, its title, or its
    position -- used in subjects like ``anyOf[ref=Config]``."""
    if isinstance(raw, dict) and isinstance(raw.get("$ref"), str):
        return f"ref={raw['$ref'].rstrip('/').rsplit('/', 1)[-1]}"
    if isinstance(resolved, dict) and resolved.get("title"):
        return f"title={resolved['title']}"
    return f"branch {index}"


def _branch_similarity(old_b, new_b):
    """Deterministic similarity between two resolved branch schemas.

    Same ``type`` set: +1.0 (partial overlap +0.5). Property-name Dice
    coefficient scaled by 2. Shared ``const`` / ``enum`` values add up to
    +1. Otherwise (no properties, no type signal) fall back to the
    fraction of shared top-level keywords.
    """
    if not isinstance(old_b, dict) or not isinstance(new_b, dict):
        return 0.0
    score = 0.0
    old_t, new_t = _type_set(old_b), _type_set(new_b)
    if old_t is not None and new_t is not None:
        if old_t == new_t:
            score += 1.0
        elif old_t & new_t:
            score += 0.5
    old_p = set((old_b.get("properties") or {}).keys())
    new_p = set((new_b.get("properties") or {}).keys())
    if old_p or new_p:
        union = old_p | new_p
        if union:
            score += 2.0 * len(old_p & new_p) / len(union)
    old_e = old_b.get("enum") or ([old_b["const"]] if "const" in old_b else [])
    new_e = new_b.get("enum") or ([new_b["const"]] if "const" in new_b else [])
    if old_e and new_e:
        shared = [v for v in old_e if v in new_e]
        score += len(shared) / max(len(old_e), len(new_e))
    if score == 0.0:
        keys = (set(old_b) | set(new_b)) - {"title", "description"}
        if keys:
            score = len(set(old_b) & set(new_b)) / len(keys)
    return score


def _match_branches(old_raw, new_raw, old_res, new_res):
    """Pair up branches of a composition list. Returns (pairs, removed,
    added): index pairs, leftover old indices, leftover new indices.

    Three deterministic passes, each branch used at most once:
    1. identical resolved content (so pure reordering is silent);
    2. a strong key -- the raw ``$ref`` string first, then ``title`` --
       when it identifies exactly one unused branch on the other side;
    3. structural similarity: candidate pairs at or above
       ``BRANCH_MATCH_THRESHOLD``, taken greedily by descending score
       (ties broken by old then new index).
    """
    used_old, used_new, pairs = set(), set(), []

    def free_old():
        return [i for i in range(len(old_res)) if i not in used_old]

    def free_new():
        return [j for j in range(len(new_res)) if j not in used_new]

    for i in free_old():
        canon = _canonical(old_res[i])
        for j in free_new():
            if _canonical(new_res[j]) == canon:
                pairs.append((i, j))
                used_old.add(i)
                used_new.add(j)
                break

    def strong_key(raw, res, which):
        if which == "ref":
            if isinstance(raw, dict) and isinstance(raw.get("$ref"), str):
                return raw["$ref"]
            return None
        if isinstance(res, dict) and res.get("title"):
            return str(res["title"])
        return None

    for which in ("ref", "title"):
        for i in free_old():
            key = strong_key(old_raw[i], old_res[i], which)
            if key is None:
                continue
            candidates = [
                j
                for j in free_new()
                if strong_key(new_raw[j], new_res[j], which) == key
            ]
            if len(candidates) == 1:
                j = candidates[0]
                pairs.append((i, j))
                used_old.add(i)
                used_new.add(j)

    scored = []
    for i in free_old():
        for j in free_new():
            score = _branch_similarity(old_res[i], new_res[j])
            if score >= BRANCH_MATCH_THRESHOLD:
                scored.append((-score, i, j))
    for _neg, i, j in sorted(scored):
        if i not in used_old and j not in used_new:
            pairs.append((i, j))
            used_old.add(i)
            used_new.add(j)

    removed = [i for i in range(len(old_res)) if i not in used_old]
    added = [j for j in range(len(new_res)) if j not in used_new]
    return sorted(pairs), removed, added


def _diff_composition(subject, old, new, changes, direction, root_old, root_new, depth):
    for keyword in _COMPOSITION_KEYWORDS:
        old_list = old.get(keyword)
        new_list = new.get(keyword)
        if not isinstance(old_list, list) and not isinstance(new_list, list):
            continue
        old_list = old_list if isinstance(old_list, list) else []
        new_list = new_list if isinstance(new_list, list) else []
        if not old_list and not new_list:
            continue
        # Compare the RESOLVED lists: identical raw $ref branches whose
        # targets changed are a real change, not a fast-path skip.
        old_res = [
            _resolve(b, root_old)[0] if isinstance(b, dict) else b for b in old_list
        ]
        new_res = [
            _resolve(b, root_new)[0] if isinstance(b, dict) else b for b in new_list
        ]
        if _canonical(old_res) == _canonical(new_res):
            continue  # unchanged (order included)
        comp_subject = f"{subject}.{keyword}"
        if not old_list or not new_list:
            changes.append(
                Change(
                    "breaking",
                    "composition-replaced",
                    comp_subject,
                    f"{keyword} {'appeared' if not old_list else 'disappeared'}: "
                    "the composition was replaced wholesale",
                )
            )
            continue
        _diff_branch_list(
            comp_subject, keyword, old_list, new_list, old_res, new_res,
            changes, direction, root_old, root_new, depth,
        )


def _diff_branch_list(subject, keyword, old_list, new_list, old_res, new_res,
                      changes, direction, root_old, root_new, depth):
    pairs, removed, added = _match_branches(old_list, new_list, old_res, new_res)

    if not pairs:
        # Nothing matched anything: report one wholesale replacement
        # rather than silence or a pile of add/remove findings.
        changes.append(
            Change(
                "breaking",
                "composition-replaced",
                subject,
                f"no {keyword} branch from the old schema matches the new one",
            )
        )
        return

    for i, j in pairs:
        label = _branch_label(old_list[i], old_res[i], i)
        branch_subject = f"{subject}[{label}]"
        old_ref = old_list[i].get("$ref") if isinstance(old_list[i], dict) else None
        new_ref = new_list[j].get("$ref") if isinstance(new_list[j], dict) else None
        if old_ref and new_ref and old_ref != new_ref:
            changes.append(
                Change(
                    "routing",
                    "composition-branch-ref-changed",
                    branch_subject,
                    f"{old_ref} -> {new_ref}",
                )
            )
        if isinstance(old_res[i], dict) and isinstance(new_res[j], dict):
            _diff_schema_node(
                branch_subject, old_res[i], new_res[j], changes,
                direction, root_old, root_new, depth + 1,
            )
        elif _canonical(old_res[i]) != _canonical(new_res[j]):
            changes.append(
                Change(
                    "breaking",
                    "composition-replaced",
                    branch_subject,
                    "branch is not an object schema and changed",
                )
            )

    # Severity: a union branch added/removed widens/narrows the value
    # space (the enum rule); an allOf subschema added/removed narrows /
    # widens it (an intersection). Both reuse _sev_for_direction.
    is_union = keyword in ("anyOf", "oneOf")
    for i in removed:
        label = _branch_label(old_list[i], old_res[i], i)
        if is_union:
            sev = _sev_for_direction(direction, widened=False)
            kind = "composition-branch-removed"
        else:
            sev = _sev_for_direction(direction, widened=True)
            kind = "composition-constraint-removed"
        changes.append(Change(sev, kind, f"{subject}[{label}]"))
    for j in added:
        label = _branch_label(new_list[j], new_res[j], j)
        if is_union:
            sev = _sev_for_direction(direction, widened=True)
            kind = "composition-branch-added"
        else:
            sev = _sev_for_direction(direction, widened=False)
            kind = "composition-constraint-added"
        changes.append(Change(sev, kind, f"{subject}[{label}]"))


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
