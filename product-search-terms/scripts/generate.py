"""Generate ordered search terms from a bilingual visual profile, using stdin/stdout."""
import json
import re
import sys
import unicodedata

# English modifiers precede the category. Spanish modifiers follow it.
ORDER = {"shein_us": ("en", "pablcgs"), "mercado_mx": ("es", "cpgabls")}
FIELDS = dict(c="category", g="audience", p="primary", a="detail", b="accent",
              l="length", s="style")
ROUNDS = ("cgpals", "cgpab", "cgpa", "cgpl", "cgps", "cgpb", "cgp", "cgs", "cg")


def words(text):
    return re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", text.casefold())
                      .encode("ascii", "ignore").decode())


def generate(profile):
    if not isinstance(profile, dict) or "category" not in profile:
        raise ValueError("Provide a bilingual category")
    if set(profile) - set(FIELDS.values()):
        raise ValueError("Unexpected fields, use the visual profile in SKILL.md")
    for key, pair in profile.items():
        if not isinstance(pair, dict) or any(
            not isinstance(pair.get(lang), str) or not words(pair[lang])
            for lang in ("en", "es")
        ):
            raise ValueError(f"{key} requires en and es phrases")
    result = {}
    for platform, (lang, order) in ORDER.items():
        available = {k: " ".join(profile[f][lang].split()) for k, f in FIELDS.items()
                     if f in profile}
        base = "".join(k for k in "cg" if k in available)
        seen, rows = set(), []
        # Missing evidence can collapse rounds. Keep specific combinations first.
        choices = [set(pattern).intersection(available) for pattern in ROUNDS]
        for keys in sorted(choices, key=len, reverse=True):
            used = [k for k in order if k in keys]
            query = " ".join(available[k] for k in used)
            signature = tuple(sorted(words(query)))
            if signature in seen or len(query) > 120:
                continue
            seen.add(signature)
            rows.append(dict(query=query, features=[FIELDS[k] for k in used]))
        if not rows or set(rows[-1]["features"]) != {FIELDS[k] for k in base}:
            raise ValueError("Check category and audience length or overlapping features")
        result[platform] = dict(initial=rows[:3], expansion=rows[3:])
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(generate(json.load(sys.stdin)), ensure_ascii=False, indent=2))
    except ValueError as exc:
        sys.exit(str(exc))
