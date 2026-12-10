from collections import OrderedDict
from threading import Lock

from app.errors import Conflict, Missing
from app.inventory import change_number, raw_digest, rows_at_head, snapshot_digest
from app.jsoncodec import dump, integer, load
from app.policies import get
from app.postings import build

# Published documents are immutable for a given generation, so parsed snapshots
# can be reused between requests. The stored checksum is still re-verified from
# the raw text on every read, which keeps storage-divergence detection intact.
_PARSED = OrderedDict()
_PARSED_LOCK = Lock()
_PARSED_LIMIT = 16


def _parsed_snapshot(generation, checksum, raw):
    with _PARSED_LOCK:
        cached = _PARSED.get((generation, checksum))
        if cached is not None:
            _PARSED.move_to_end((generation, checksum))
            return cached
    rows = [(key, sequence, load(body)) for key, sequence, body in raw]
    with _PARSED_LOCK:
        _PARSED[(generation, checksum)] = rows
        _PARSED.move_to_end((generation, checksum))
        while len(_PARSED) > _PARSED_LIMIT:
            _PARSED.popitem(last=False)
    return rows


def active(db):
    row = db.execute("SELECT releases.* FROM releases JOIN live USING(generation)").fetchone()
    return dict(row) if row else None


def require_generation(db, expected):
    integer(expected, "expected_generation")
    current = active(db)
    observed = current["generation"] if current else 0
    if observed != expected:
        raise Conflict("Publication changed", details={"generation": observed})
    return current


def get_release(db, generation):
    integer(generation, "generation", 1)
    row = db.execute("SELECT * FROM releases WHERE generation=?", (generation,)).fetchone()
    if row is None:
        raise Missing("Release does not exist")
    return dict(row)


def all_releases(db):
    return [dict(row) for row in db.execute("SELECT * FROM releases ORDER BY generation DESC LIMIT 100")]


def materialized(db, generation):
    return [(row["document_id"], row["sequence"], load(row["body"])) for row in db.execute(
        "SELECT * FROM release_documents WHERE generation=? ORDER BY document_id", (generation,))]


def checked_snapshot(db, release):
    generation = release["generation"]
    raw = [(row["document_id"], row["sequence"], row["body"]) for row in db.execute(
        "SELECT document_id,sequence,body FROM release_documents WHERE generation=? ORDER BY document_id",
        (generation,))]
    if raw_digest(raw) != release["checksum"]:
        raise Conflict("Published snapshot does not match its checksum")
    return _parsed_snapshot(generation, release["checksum"], raw)


def released_document(db, generation, document_id):
    # Read one member of a released snapshot, verifying that the stored row has
    # not diverged from the signed checksum before trusting it.
    release = get_release(db, generation)
    raw = [(row["document_id"], row["sequence"], row["body"]) for row in db.execute(
        "SELECT document_id,sequence,body FROM release_documents WHERE generation=? ORDER BY document_id",
        (generation,))]
    if raw_digest(raw) != release["checksum"]:
        raise Conflict("Published snapshot does not match its checksum")
    for key, _sequence, body in raw:
        if key == document_id:
            return load(body)
    return None


def publish(db, revision, expected, actor, reason="publish", target=None):
    previous = require_generation(db, expected)
    get(db, revision)
    if target is None:
        records = rows_at_head(db)
    else:
        template = checked_snapshot(db, get_release(db, target))
        current_by_id = {key: (seq, body) for key, seq, body in rows_at_head(db)}
        # A new value, ACL or withdrawal supersedes the historical value even during rollback.
        records = [(key, *current_by_id[key]) for key, _, _ in template if key in current_by_id]
    signature = snapshot_digest(records)
    high_water = change_number(db)
    if previous and reason == "publish" and all(
        previous[key] == value for key, value in
        (("checksum", signature), ("revision", revision), ("high_water", high_water))
    ):
        return previous
    generation = db.execute(
        "INSERT INTO releases(revision,parent,high_water,checksum,reason,actor) VALUES (?,?,?,?,?,?)",
        (revision, previous["generation"] if previous else None, high_water, signature, reason, actor)
    ).lastrowid
    db.executemany("INSERT INTO release_documents VALUES (?,?,?,?)",
                   [(generation, key, sequence, dump(body)) for key, sequence, body in records])
    build(db, generation, previous["generation"] if previous else None, records)
    db.execute("INSERT INTO live VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation",
               (generation,))
    return get_release(db, generation)
