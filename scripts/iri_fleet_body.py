"""Pull one IRI index file's body out of a sigmondb_public.iri_indices answer.

    python3 -I iri_fleet_body.py NAME ANSWER > NAME

update-iri-indices.sh asks a public host for
    SELECT name, body, sha256 FROM sigmondb_public.iri_indices WHERE name = 'NAME'
    FORMAT JSONEachRow
and passes the answer here.  It must hold exactly one row, for NAME, whose body matches its
sha256; then the body goes to stdout, byte for byte as wd30 kept it.  Anything else exits 1
with the reason on stderr, and the script moves to its next source.  This checks only that the
answer is whole and is the file asked for: whether the file is current is for the script's own
checks (acceptable()), which every source's file passes through.
"""
import hashlib
import json
import sys

PROG = "iri_fleet_body"


def body_of(name, answer):
    """NAME's body from a JSONEachRow answer; ValueError when the answer is not one whole row."""
    rows = [json.loads(ln) for ln in answer.splitlines() if ln.strip()]
    if len(rows) != 1:
        raise ValueError("%d rows for %s, expected 1" % (len(rows), name))
    row = rows[0]
    if not isinstance(row, dict) or row.get("name") != name:
        raise ValueError("the row is not %s" % name)
    body, sha = row.get("body"), row.get("sha256")
    if not isinstance(body, str) or not isinstance(sha, str):
        raise ValueError("the row has no body or sha256")
    data = body.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != sha.lower():
        raise ValueError("body does not match its sha256 (cut or altered)")
    return data


def main(argv):
    if len(argv) != 3:
        print("usage: %s NAME ANSWER" % PROG, file=sys.stderr)
        return 2
    try:
        with open(argv[2], encoding="utf-8") as f:
            data = body_of(argv[1], f.read())
    except (OSError, ValueError) as e:     # json.JSONDecodeError is a ValueError
        print("%s: %s" % (PROG, e), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
