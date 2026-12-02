#!/usr/bin/env bash
# Would the exported ontology package publish to TaxiHub? Local only: never contacts a Hub, never tags.
#
#   tools/taxihub_dryrun.sh out/<run>/taxi
#
#  1. Compile <name>-ontology with Taxi's bare compiler (the Hub worker's boundary: no Orbital standard library).
#  2. Compile <name>-bindings against it the same way. Expected to FAIL: it uses Orbital's connector annotations, so it
#     is deployment config for one Orbital, not a Hub package. Printed for the record.
#  3. Check the ontology package tree against the Hub worker's rules (TreeExporter.isExportable, coordinate, semver,
#     symlinks, README, no Orbital imports).
# Needs Docker and an Orbital image (default orbitalhq/orbital:latest); runs with --network none.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
TAXI=$(cd "${1:?usage: taxihub_dryrun.sh <taxi output folder>}" && pwd)
IMAGE=${ORBITAL_IMAGE:-orbitalhq/orbital:latest}
ONTO=$(cd "$TAXI" && ls -d *-ontology | head -1)
BIND=$(cd "$TAXI" && ls -d *-bindings 2>/dev/null | head -1)
coord() { sed -n 's/^name:[[:space:]]*//p' "$TAXI/$1/taxi.conf"; }
run() { docker run --rm --pull=never --network none -v "$TAXI":/check/packages:ro -v "$HERE":/check/tools:ro --entrypoint java "$IMAGE" -cp '/opt/service/orbital/lib/*' /check/tools/TaxiCheck.java "$@"; }
echo "== 1. $ONTO, bare compiler ($IMAGE)"
run "$(coord "$ONTO"):$ONTO:" 2>&1 | grep -v -E 'ANTLR|SLF4J'; ont=${PIPESTATUS[0]}
if [ -n "$BIND" ]; then
  echo "== 2. $BIND against it (expected to fail: Orbital-only annotations)"
  run "$(coord "$ONTO"):$ONTO:" "$(coord "$BIND"):$BIND:$(coord "$ONTO")" 2>&1 | grep -v -E 'ANTLR|SLF4J' | head -6
fi
echo "== 3. package tree rules"
python3 -I - "$TAXI/$ONTO" <<'PY'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1])
conf = (root / "taxi.conf").read_text()
name = re.search(r"^name:\s*(\S+)", conf, re.M).group(1)
version = re.search(r"^version:\s*(\S+)", conf, re.M).group(1)
problems = []
if not re.fullmatch(r"[a-z0-9.\-]+/[a-z0-9.\-]+", name): problems.append(f"coordinate {name!r} is not org/name")
if not re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.\-]+)?", version): problems.append(f"version {version!r} is not semver")
exported, ignored = [], []
for p in sorted(root.rglob("*")):
    if p.is_symlink(): problems.append(f"symlink {p}")
    if not p.is_file(): continue
    n = p.name.upper()
    ok = p.name.endswith(".taxi") or p.name == "taxi.conf" or n.startswith(("README", "LICENSE", "LICENCE")) or n.endswith(".MD")
    (exported if ok else ignored).append(str(p.relative_to(root)))
if "import com.orbitalhq" in "".join((root / f).read_text() for f in exported if f.endswith(".taxi")): problems.append("imports Orbital annotations")
if not any(f.upper().startswith("README") for f in exported): problems.append("no README")
print(f"coordinate {name}@{version}; {len(exported)} file(s) the Hub would export: {', '.join(exported)}")
if ignored: print(f"ignored by the Hub: {', '.join(ignored)}")
print("tree rules: " + ("PASS" if not problems else "FAIL " + "; ".join(problems)))
sys.exit(1 if problems else 0)
PY
tree=$?
[ "$ont" = 0 ] && [ "$tree" = 0 ] && echo "TAXIHUB DRY RUN: PASS ($ONTO publishable)" || { echo "TAXIHUB DRY RUN: FAIL"; exit 1; }
