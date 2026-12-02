"""Build the NLSY97 slice's records from the NLS codebook and the cohort file, 1997-2023.

Usage:
    python build/build_records.py     (make build; run under the memory cap)

Reads build/slice.yaml, the codebook inside data/raw/1997-2023/nlsy97_all_1997-2023.zip (the
slice's entries are copied to data/interim/slice.cdb) and the slice's columns
(data/interim/slice_wide.csv, from scripts/extract_slice.py). Writes
metadata/releases/1997-2023/<table>/variables.jsonl and build/report.md.

A record is a question name; each survey year's entry for it is one codebook entry and one column
(a reference number). Where each field comes from (STANDARD.md §3):
- label: the latest year's codebook title; question text, universe, codes and labels, ranges,
  implied decimals, the reserved codes -1 to -5 and every count: the codebook
- source_columns: the codebook's reference number for each year (R03206.00 is column R0320600)
- availability by year and n: the data (values that aren't negative codes)
- missing types of the reserved codes: rule nlsy_reserved_codes, from NLS's labels
- measure: build/slice.yaml (hand)
- SURVEY_YEAR, the person_year table's year: rule nlsy_reshape
- questions[].reference_period: rule nlsy_reference_period, from explicit phrases in the text
"""

import collections
import json
import re
import zipfile
from pathlib import Path

import pandas as pd
import yaml

import nlsy_cdb

ROOT = Path(__file__).resolve().parents[1]
ZIP = ROOT / "data/raw/1997-2023/nlsy97_all_1997-2023.zip"
INTERIM = ROOT / "data/interim"
META = ROOT / "metadata"
DATASET = "nlsy97"
RULE_VERSION = "0.1"
CODEBOOK, DATA = "nlsy97-codebook", "nlsy97-all-1997-2023"
GO_TO = re.compile(r"\s*\(Go To [A-Z]\d{5}\.\d{2}\)\s*$")

# Rule nlsy_reserved_codes: NLS reserves -1 to -5 for every variable and prints each one's count
# under its codebook entry. The types come from the labels.
# Rule nlsy_variable_type: what kind of variable a question name is, from NLS's "Types of Variables"
# page: names starting CV_ are created variables (made by NLS from several answers); KEY! names are
# round-1 symbols (set by survey staff to route the interview); event-history arrays are created.
TYPES_SOURCE = "nlsy97-types-of-variables"
WEIGHTS_SOURCE = "nlsy97-weights-design-effects"
DESIGN = {"SAMPLING_WEIGHT_CC": "weight", "VSTRAT": "design", "VPSU": "design", "RNI": "administrative"}


def variable_type(name, arrays):
    if name in DESIGN:
        return DESIGN[name]
    if name.startswith("CV_") or any(name.startswith(a + "_") for a in arrays):
        return "computed"
    if name.startswith("KEY!"):
        return "administrative"
    return None


# Rule nlsy_round_title: a title that differs between rounds only in its round number
# ("ROUND 21 SAMPLING WEIGHT ...") is given without it.
ROUND_IN_TITLE = re.compile(r"^ROUND \d+ ")

# Labels the codebook gives to a bin of values ("29: Age 29 or greater", "30 TO 31: Age 30 or
# greater") rather than to a code: the data hold the exact values.
BIN_LABEL = re.compile(r"\b(or greater|or more|or older)\s*$", re.I)

RESERVED = {-1: ("Refusal", ["refused"], None),
            -2: ("Don't know", ["dk"], None),
            -3: ("Invalid skip", ["no_answer"], "An invalid skip: the respondent wasn't asked a question they should have been."),
            -4: ("Valid skip", ["inap"], None),
            -5: ("Non-interview", ["not_asked"], "The respondent wasn't interviewed in that survey year.")}


def slice_cdb(names):
    """The slice's codebook entries, copied out of the 329 MB codebook once (streamed)."""
    out = INTERIM / "slice.cdb"
    if out.exists():
        return out
    head = re.compile(r"^[A-Z]\d{5}\.\d{2} +\[([^\]]+)\]")
    keep = False
    with zipfile.ZipFile(ZIP) as z, z.open("nlsy97_all_1997-2023.cdb") as f, open(out, "w") as w:
        for raw in f:
            line = raw.decode("latin-1")
            m = head.match(line)
            if m:
                keep = m.group(1) in names or any(
                    n.startswith("__prefix__") and m.group(1).startswith(n[len("__prefix__"):] + "_") for n in names)
            if keep:
                w.write(line)
    return out


GROUPS = []
ARRAY_HEAD = re.compile(r"^([A-Z][A-Z_]*?)_\d{4}\.\d{2}$")


def slice_names(spec):
    """The question names to copy out of the codebook: the tables' names, and for each array prefix,
    every name that starts with it (prefix_YYYY.MM)."""
    names = {n for t in spec["tables"].values() for n in t}
    prefixes = {p for arrays in (spec.get("arrays") or {}).values() for p in arrays}
    return names | {f"__prefix__{p}" for p in prefixes}


def tokens_by_column():
    """{column: Counter(token)} from the slice's columns, cells as written."""
    wide = pd.read_csv(INTERIM / "slice_wide.csv", dtype=str, keep_default_na=False)
    return {c: collections.Counter(wide[c]) for c in wide.columns}, len(wide)


# Rule nlsy_reference_period: the period a wording states, from explicit phrases only. A wording
# with none ("In general, how is your health?") gets no reference_period.
PERIODS = [(re.compile(r"since (the )?last interview", re.I), "since_last_interview", None),
           (re.compile(r"(within|during|in) the past twelve months|past 12 months", re.I), "past_months", 12),
           (re.compile(r"(past|last) 30 days", re.I), "past_30_days", None),
           (re.compile(r"during the (last|past) month", re.I), "past_months", 1),
           (re.compile(r"\bhave you ever\b", re.I), "ever", None),
           (re.compile(r"as of (the )?(survey|interview) date", re.I), "as_of_interview", None),
           (re.compile(r"in the previous year", re.I), "calendar_year", None)]


def reference_period(text):
    for pattern, kind, months in PERIODS:
        if pattern.search(text):
            return kind, months
    return None


def is_valid_token(t):
    """Not empty and not one of NLS's reserved codes -1 to -5 (other negatives, such as a family
    income below -$2,999, are values)."""
    return t not in ("", "-1", "-2", "-3", "-4", "-5")


def norm(label):
    return re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()


def labels_note(labels, rounds):
    """The codebook's labels for one code, each with the rounds it was used in."""
    def spans(years):
        idx = sorted(rounds.index(y) for y in years)
        runs, start = [], idx[0]
        for a, b in zip(idx, idx[1:] + [None]):
            if b != a + 1:
                runs.append(str(rounds[start]) if start == a else f"{rounds[start]}-{rounds[a]}")
                start = b
        return ", ".join(runs)
    merged = collections.OrderedDict()    # labels that differ only in case or punctuation are one label
    for label, years in labels.items():
        key = norm(label)
        first, ys = merged.get(key, (label, []))
        merged[key] = (label, ys + years)  # shown in its latest form
    return "The codebook's label in each round: " + "; ".join(
        f"\"{l}\" ({spans(sorted(y, key=rounds.index))})" for l, y in merged.values()) + "."


def years_text(years):
    return ", ".join(map(str, years))


def build_record(name, table, entries, measure, spec, tokens):
    es = sorted(entries, key=lambda e: str(e["year"]))
    last = es[-1]
    hand = {"origin": "hand", "author": spec["author"], "date": spec["date"],
            "note": "Chosen from the codebook's codes, labels and description (build/slice.yaml)."}
    fields = {"measure": hand}
    record = {"dataset": DATASET, "release": spec["release"], "table": table, "name": name, "label": last["title"]}
    vtype = variable_type(name, spec.get("arrays", {}).get(table, {}))
    if vtype:
        record["variable_type"] = vtype
        fields["variable_type"] = {"origin": "rule", "rule": "nlsy_variable_type", "rule_version": RULE_VERSION,
                                   "source": TYPES_SOURCE,
                                   "note": "From the question name, as NLS's Types of Variables page describes: "
                                           "CV_ names are variables NLS created from several answers, KEY! names "
                                           "are round-1 symbols, which NLS's interview software uses to route "
                                           "the interview, and event history variables are created; the weight, variance stratum, variance PSU and "
                                           "reason for non-interview are named here."}
    notes = []
    titles = collections.OrderedDict()
    for e in es:
        titles.setdefault(e["title"], []).append(e["year"])
    plain = {ROUND_IN_TITLE.sub("", t) for t in titles}
    if len(titles) > 1 and len(plain) == 1:
        record["label"] = plain.pop()
        fields["label"] = {"origin": "rule", "rule": "nlsy_round_title", "rule_version": RULE_VERSION,
                           "source": CODEBOOK,
                           "note": "The codebook's title, which differs between rounds only in its round "
                                   "number (\"ROUND 21 ...\"), given without it."}
    elif len(titles) > 1:
        fields["label"] = {"origin": "publisher", "source": CODEBOOK,
                           "note": "The latest round's title. The codebook's titles by round: "
                                   + "; ".join(f"{t} ({years_text(y)})" for t, y in titles.items()) + "."}
    wordings = collections.OrderedDict()
    for e in es:
        if e["text"] and not e["text"].startswith("COMMENT:"):
            wordings.setdefault(" ".join(e["text"].split()), []).append(e["year"])
    # A created variable keeps its text as a question only when the text states a reference period,
    # which pdt.panel reads (questions[].reference_period); otherwise the text describes it.
    describes = vtype in ("weight", "design", "administrative") or (
        vtype == "computed" and not any(reference_period(w) for w in wordings))
    if wordings and describes:
        last_text = list(wordings)[-1]
        record["description"] = last_text
        fields["description"] = {"origin": "publisher", "source": CODEBOOK,
                                 "note": "The codebook's text for the latest round, which describes the "
                                         "variable rather than giving a question asked."
                                         + ("" if len(wordings) == 1 else " Earlier rounds' text: "
                                            + "; ".join(f"\"{w}\" ({years_text(y)})" for w, y in list(wordings.items())[:-1]) + ".")}
    elif wordings:
        record["questions"] = []
        for t, y in wordings.items():
            q = {"text": t, "waves": y}
            period = reference_period(t)
            if period:
                q["reference_period"] = period[0]
                if period[1]:
                    q["months"] = period[1]
            record["questions"].append(q)
        if any("reference_period" in q for q in record["questions"]):
            fields["questions"] = {"origin": "publisher", "source": CODEBOOK,
                                   "note": "The codebook's text. The period it refers to (such as \"in the past "
                                           "30 days\" or \"since the last interview\") is read from the text by rule "
                                           f"nlsy_reference_period {RULE_VERSION}."}
    notes += sorted({" ".join(e["text"][len("COMMENT:"):].split()) for e in es if e["text"].startswith("COMMENT:")})
    universes = collections.OrderedDict()
    for e in es:
        universes.setdefault(e["universe"], []).append(e["year"])
    stated = [(u, y) for u, y in universes.items() if u]
    if len(universes) == 1 and stated:
        record["universe"] = stated[0][0]
    elif stated:  # a universe by wave (STANDARD.md §4.1); years whose entry states none are left out
        record["universe"] = [{"text": u, "waves": y} for u, y in stated]
        if len(stated) < len(universes):
            fields["universe"] = {"origin": "publisher", "source": CODEBOOK,
                                  "note": "The codebook states no universe for "
                                          + years_text(universes.get("", [])) + "."}
    # Codes: the latest year's label; n is the codebook's count summed over the years, which is the
    # count in the long table.
    values, counts, lows, highs, relabeled = {}, collections.Counter(), [], [], []
    by_wave = collections.defaultdict(list)   # code -> [{wave, n}], the codebook's count in each year
    labels_by_code = {}                       # code -> {label: [years]}, the codebook's label in each year
    for e in es:
        for code, (_, n) in e["reserved"].items():
            by_wave[code].append({"wave": e["year"], "n": n})
        for n, code, label in e["rows"]:
            if isinstance(code, tuple):
                lows.append(code[0])
                highs.append(code[1])
                continue
            label = GO_TO.sub("", label).strip()
            if not label or (measure in ("continuous", "count") and BIN_LABEL.search(label)):
                lows.append(code)
                highs.append(code)
                continue
            labels_by_code.setdefault(code, collections.OrderedDict()).setdefault(label, []).append(e["year"])
            if code in values and values[code].lower() != label.lower():
                relabeled.append(f"{code}: '{values[code]}' -> '{label}' ({e['year']})")
            values[code] = label
            counts[code] += n
            by_wave[code].append({"wave": e["year"], "n": n})
    reserved_n = collections.Counter()
    for e in es:
        for code, (_, n) in e["reserved"].items():
            reserved_n[code] += n
    spans = len(es) > 1
    out_values = [dict({"code": c, "label": l, "kind": "valid", "n": counts[c]},
                       **({"counts": by_wave[c]} if spans else {}),
                       **({"note": labels_note(labels_by_code[c], [e["year"] for e in es])}
                          if len({norm(x) for x in labels_by_code.get(c, {})}) > 1 else {}))
                  for c, l in values.items()]
    for code, (label, types, note) in RESERVED.items():
        if reserved_n.get(code):   # reserved codes the variable never uses are left out
            out_values.append({"code": code, "label": label, "kind": "missing", "missing_types": types,
                               "n": reserved_n[code], **({"counts": by_wave[code]} if spans else {}),
                               "origin": {"origin": "rule", "rule": "nlsy_reserved_codes", "rule_version": RULE_VERSION,
                                          "source": CODEBOOK,
                                          "note": "NLS reserves -1 to -5 and counts them under every entry; the type "
                                                  "is from the label." + (f" {note}" if note else "")}})
    if name == "SAMPLING_WEIGHT_CC":
        out_values.insert(0, {"code": 0, "label": "Did not take part in this round", "kind": "valid",
                              "origin": {"origin": "publisher", "source": WEIGHTS_SOURCE,
                                         "note": "NLS's Sample Weights & Design Effects page: \"If a NLSY97 "
                                                 "respondent has a weight of 0, he or she did not participate in "
                                                 "that survey round.\""}})
    record["values"] = out_values
    fields["values"] = {"origin": "publisher", "source": CODEBOOK,
                        "note": "The codebook's codes and labels (the latest year's label, without routing such as "
                                "'(Go To R21895.00)'); counts are the codebook's count in each year, n their sum."}
    if lows:
        record["valid_range"] = {"min": min(lows), "max": max(highs), "note": "The codebook's code ranges."}
        fields["valid_range"] = {"origin": "publisher", "source": CODEBOOK}
    elif not values and all(e["min"] is not None for e in es):
        record["valid_range"] = {"min": min(e["min"] for e in es), "max": max(e["max"] for e in es),
                                 "note": "The codebook lists no codes; its Min and Max."}
        fields["valid_range"] = {"origin": "publisher", "source": CODEBOOK}
    top = re.search(r"Topcoded[^*]*?(?=\*/|$)", " ".join(" ".join(es[-1]["text"].split()).split("/*")))
    if top and record.get("valid_range"):
        record["valid_range"]["top_coded"] = True
        record["valid_range"]["note"] = "The codebook: \"" + top.group(0).strip() + "\""
    m = re.search(r"(\d+) IMPLIED DECIMAL", " ".join(e["text"] for e in es), re.I)
    if m:
        record["implied_decimals"] = int(m.group(1))
        fields["implied_decimals"] = {"origin": "publisher", "source": CODEBOOK,
                                      "note": "The entry's note: 'N IMPLIED DECIMAL PLACES'."}
    record["measure"] = measure
    present = [t for e in es for t in tokens[e["column"]] if t != ""]
    record["storage_type"] = "integer" if all(re.fullmatch(r"-?\d+", t) for t in present) else "float"
    fields["storage_type"] = {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                              "source": DATA}
    record["source_columns"] = [{"waves": [e["year"]], "column": e["column"]} for e in es]
    fields["source_columns"] = {"origin": "publisher", "source": CODEBOOK,
                                "note": "Each year's reference number (R03206.00 is column R0320600)."}
    record["availability"] = [{"wave": e["year"], "n": sum(k for t, k in tokens[e["column"]].items() if is_valid_token(t))}
                              for e in es]
    fields["availability"] = {"origin": "data_file", "source": DATA, "note": "n counts values that aren't empty or NLS's reserved codes -1 to -5."}
    if notes:
        record["notes"] = "\n".join(notes)
    record["source_location"] = {"source": CODEBOOK, "anchor": last["rnum"]}
    record["provenance"] = {"record": {"origin": "publisher", "source": CODEBOOK}, "fields": fields}
    return record


# Rule nlsy_role (STANDARD §4.1): a record's role from what the build knows. slice.yaml `roles` (hand) gives
# the rest, and overrides nothing the rule sets.
ROLE_RULE_VERSION = "0.1"
ROLE_BY_TYPE = {"weight": "weight", "design": "design", "computed": "recode", "administrative": "administrative"}


def set_role(record, keys, spec):
    name, vtype = record["name"], record.get("variable_type")
    hand = (spec.get("roles") or {}).get("entries") or {}
    if name in keys:
        role, note = "identifier", "In the table's key (dataset.yaml)."
    elif name in hand:
        e = hand[name]
        record["role"] = e["role"]
        record["provenance"].setdefault("fields", {})["role"] = {
            "origin": "hand", "author": spec["roles"]["author"], "date": str(spec["roles"]["date"]),
            "note": " ".join(e["note"].split())}
        return
    elif vtype in ROLE_BY_TYPE:
        role = ROLE_BY_TYPE[vtype]
        note = {"weight": "The design's weight.", "design": "The design's variance stratum or PSU.",
                "recode": "A variable NLS created from several answers (CV_ names and event history arrays, "
                          "NLS's Types of Variables page).",
                "administrative": "A round-1 symbol (KEY!), which survey staff set to route the interview, or "
                                  "the reason for non-interview (NLS's Types of Variables page)."}[role]
    elif "questions" in record:
        role, note = "answer", "A question asked of the respondent (the codebook gives its text)."
    else:
        raise SystemExit(f"no role for {name}: add it to slice.yaml `roles`")
    record["role"] = role
    record["provenance"].setdefault("fields", {})["role"] = {
        "origin": "rule", "rule": "nlsy_role", "rule_version": ROLE_RULE_VERSION, "note": note}


def survey_year_record(spec, years, persons):
    rule = {"origin": "rule", "rule": "nlsy_reshape", "rule_version": RULE_VERSION, "source": DATA,
            "note": "The survey year of the codebook entry each cell came from; person_year has one row per "
                    "respondent and survey year."}
    return {"dataset": DATASET, "release": spec["release"], "table": "person_year", "name": "SURVEY_YEAR",
            "label": "Survey year of the row", "storage_type": "integer", "measure": "categorical",
            "variable_type": "design", "valid_range": {"min": min(years), "max": max(years)},
            "availability": [{"wave": y, "n": persons} for y in years],
            "provenance": {"record": rule, "fields": {}}}


def check_codes(record, entries, tokens):
    """C4: tokens in the data the record doesn't cover."""
    if record["measure"] in ("identifier", "weight"):
        return []
    listed = {v["code"] for v in record.get("values", [])}
    vr = record.get("valid_range")
    out = []
    for e in entries:
        for t, n in tokens[e["column"]].items():
            if t == "":
                continue
            c = float(t)
            c = int(c) if c.is_integer() else c
            if c not in listed and not (vr and vr["min"] <= c <= vr["max"]):
                out.append(f"- `{record['name']}` {e['year']} ({e['column']}): code {t} occurs {n:,} times, not documented")
    return out


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    names = slice_names(spec)
    by_name = collections.defaultdict(list)
    for e in nlsy_cdb.entries(slice_cdb(names)):
        by_name[e["name"]].append(e)
    for table, arrays in (spec.get("arrays") or {}).items():
        for prefix, measure in arrays.items():
            members = sorted(n for n in by_name if n.startswith(prefix + "_"))
            spec["tables"][table].update({n: measure for n in members})
            GROUPS.append({"id": f"array-{prefix.lower().replace('_', '-')}", "kind": "other",
                           "label": f"{prefix}: an NLS event history array ({len(members)} monthly variables)",
                           "members": [{"release": spec["release"], "table": table, "name": n} for n in members],
                           "ordered": True,
                           "origin": {"origin": "publisher", "source": CODEBOOK,
                                      "note": "NLSY97 Codebook Supplement, Appendix 6: Event History Creation and "
                                              "Documentation; one variable per month, created by NLS from the "
                                              "marriage and cohabitation questions of every round. For "
                                              "MAR_STATUS, Appendix 6 says the array begins in \"the month "
                                              "that the respondent turned 14\" and ends \"in the month that he "
                                              "or she was last interviewed\"."}})
    tokens, persons = tokens_by_column()
    years = sorted({e["year"] for n in spec["tables"]["person_year"] for e in by_name[n] if isinstance(e["year"], int)})
    problems, report, total = [], [], 0
    for table, variables in spec["tables"].items():
        records = []
        for name, measure in variables.items():
            entries = by_name[name]
            rec = build_record(name, table, entries, measure, spec, tokens)
            if table == "person_year" and name == "PUBID":
                n = rec["availability"][0]["n"]
                rec["source_columns"] = [{"waves": years, "column": entries[0]["column"]}]
                rec["availability"] = [{"wave": y, "n": n} for y in years]
                rec["notes"] = "The respondent's id, repeated on each of their rows (one per survey year)."
            problems += check_codes(rec, entries, tokens)
            records.append(rec)
        if table == "person_year":
            records.insert(1, survey_year_record(spec, years, persons))
        dataset = yaml.safe_load((ROOT / "dataset.yaml").read_text())
        rel = next(r for r in dataset["releases"] if str(r["id"]) == spec["release"])
        keys = next(t for t in rel["tables"] if t["id"] == table).get("key") or []
        for rec in records:
            set_role(rec, keys, spec)
        write_jsonl(META / "releases" / spec["release"] / table / "variables.jsonl", records)
        report += [f"## {table}", "", f"- {len(records)} records", ""]
        total += len(records)
    write_jsonl(META / "groups.jsonl", GROUPS)
    lines = [f"# Build report: {DATASET}, release {spec['release']}", "",
             "Generated by `build/build_records.py`. Do not edit.", "", f"- Records: {total}",
             f"- Respondents: {persons:,}; survey years: {years_text(years)}", ""] + report
    lines += ["## Codes in the data the records don't cover", ""] + (problems or ["None."])
    (ROOT / "build" / "report.md").write_text("\n".join(lines) + "\n")
    print(f"{total} records; see build/report.md")


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
