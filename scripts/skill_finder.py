#!/usr/bin/env python3
"""Read-only Vercel Labs skills.sh finder for BRO.

Usage:
  python3 scripts/skill_finder.py find "<query>" [--limit N] [--owner X]
  python3 scripts/skill_finder.py show "<owner/repo@skill>" [--max-chars N]

NEVER installs anything. `show` downloads the SKILL.md text from GitHub so BRO
can vet it before converting it into brain/skills/<name>.md via save_skill.
"""
import argparse, json, os, re, subprocess, sys, urllib.request

ANSI = re.compile(r"\x1b\[[0-9;]*m")
ENTRY = re.compile(r"^(?P<src>[\w.\-]+/[\w.\-]+@[\w.:\-]+)\s+(?P<installs>[\d.,]+[KMB]?)\s+installs\s*$")
URL = re.compile(r"^\s*[└├]?\s*(https://skills\.sh/\S+)\s*$")


def _run(cmd, timeout=120):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return ANSI.sub("", (p.stdout or "") + (p.stderr or ""))


def find(query, limit=10, owner=None):
    cmd = ["npx", "-y", "skills", "find", query]
    if owner:
        cmd += ["--owner", owner]
    out = _run(cmd)
    results, cur = [], None
    for line in out.splitlines():
        line = line.rstrip()
        m = ENTRY.match(line.strip())
        if m:
            cur = {"source": m.group("src"), "installs": m.group("installs"), "url": ""}
            results.append(cur)
            continue
        u = URL.match(line)
        if u and cur and not cur["url"]:
            cur["url"] = u.group(1)
    return {"status": "ok", "query": query, "count": len(results[:limit]),
            "results": results[:limit]}


def _gh_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "bro-pi-skill-finder",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _raw(owner, repo, path):
    for br in ("main", "master"):
        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{br}/{path}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bro-pi-skill-finder"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            continue
    return None


def show(source, max_chars=6000):
    if "@" not in source or "/" not in source:
        return {"status": "error", "error": "source must look like owner/repo@skill"}
    repo_part, skill = source.split("@", 1)
    owner, repo = repo_part.split("/", 1)
    skill_key = re.split(r"[:/]", skill)[-1].lower()
    try:
        tree = _gh_json(f"https://api.github.com/repos/{owner}/{repo}/git/trees/HEAD?recursive=1")
    except Exception as e:
        return {"status": "error", "error": f"github tree fetch failed: {e}"}
    paths = [t["path"] for t in tree.get("tree", []) if t.get("type") == "blob"]
    all_md = [p for p in paths if p.lower().endswith("skill.md")]
    if not all_md:
        return {"status": "error", "error": "no SKILL.md found in repo"}
    toks = [t for t in re.split(r"[-_.:/]", skill_key) if len(t) > 2]
    scored = []
    for p in all_md:
        pl = p.lower()
        score = sum(1 for t in toks if t in pl)
        if skill_key in pl:
            score += 10
        scored.append((score, len(p), p))
    scored.sort(key=lambda x: (-x[0], x[1]))
    if scored[0][0] == 0:
        return {"status": "error", "error": "no matching SKILL.md in repo",
                "available": [x[2] for x in scored][:15]}
    path = scored[0][2]
    text = _raw(owner, repo, path)
    if text is None:
        return {"status": "error", "error": f"could not download {path}"}
    return {"status": "ok", "source": source, "path": path,
            "chars": len(text), "truncated": len(text) > max_chars,
            "skill_md": text[:max_chars]}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find"); f.add_argument("query"); f.add_argument("--limit", type=int, default=10); f.add_argument("--owner")
    s = sub.add_parser("show"); s.add_argument("source"); s.add_argument("--max-chars", type=int, default=6000)
    a = ap.parse_args()
    res = find(a.query, a.limit, a.owner) if a.cmd == "find" else show(a.source, a.max_chars)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
