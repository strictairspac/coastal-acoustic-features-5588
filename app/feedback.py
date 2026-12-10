from collections import Counter
from uuid import uuid4

from app import policies, releases
from app.domain.feature_vector import Acoustic
from app.errors import BusinessError, Forbidden, Missing
from app.jsoncodec import dump, load, text

EVENTS = {"opened", "selected", "completed", "rejected"}


def expose(db, actor, generation, result):
    impression = uuid4().hex
    ids = list(dict.fromkeys(item["id"] for item in result["items"]))
    db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
               (impression, actor, generation, dump(ids)))
    return impression


def _eligible(record, policy):
    if not isinstance(record, dict) or record.get("state") != "available":
        return False
    try:
        vector = Acoustic.decode(record, policy)
    except (ValueError, KeyError, TypeError, OverflowError):
        return False
    return vector.meets(policy["minimum_coverage"])


def _has_unconfirmed_risk(db, generation, item, policy):
    # A staged change that has not been signed yet can still change whether the
    # segment is usable. Until it is signed we keep the audition open but do not
    # let it take a slot that may become unusable.
    head = db.execute("SELECT sequence,body,withdrawn FROM documents WHERE id=?", (item,)).fetchone()
    if head is None:
        return False
    released = db.execute("SELECT sequence FROM release_documents WHERE generation=? AND document_id=?",
                          (generation, item)).fetchone()
    released_sequence = released["sequence"] if released else 0
    if head["sequence"] <= released_sequence:
        return False
    if head["withdrawn"]:
        return True
    try:
        draft = load(head["body"])
    except BusinessError:
        return True
    return not _eligible(draft, policy)


def _selection(db, item):
    # Judge a selection against the release that is signed right now, not the
    # generation the sheet was opened on: a re-transcribed, unchanged segment
    # (A) stays selectable by its original sheet, while a segment held or
    # withdrawn in a newer signed release (B) can no longer be back-selected.
    current = releases.active(db)
    if current is None:
        return False, False
    policy = policies.get(db, current["revision"])
    record = releases.released_document(db, current["generation"], item)
    if not _eligible(record, policy):
        return False, False
    counted = not _has_unconfirmed_risk(db, current["generation"], item, policy)
    return True, counted


def _saved(db, key, item, event):
    row = db.execute("SELECT counted FROM responses WHERE impression=? AND item=? AND event=?",
                     (key, item, event)).fetchone()
    return None if row is None else bool(row["counted"])


def record(db, actor, payload):
    key = text(payload.get("impression_id"), "impression", 32)
    item = text(payload.get("item_id"), "item", 80)
    event = text(payload.get("event"), "event", 30)
    if event not in EVENTS:
        raise BusinessError("Unknown feedback event")
    row = db.execute("SELECT * FROM impressions WHERE id=?", (key,)).fetchone()
    if row is None:
        raise Missing("Impression does not exist")
    if row["actor"] != actor:
        raise Forbidden("Impression belongs to a different actor")
    if item not in load(row["ids"]):
        raise BusinessError("Item was absent from the recorded response")
    counted = True
    if event == "selected":
        saved = _saved(db, key, item, event)
        if saved is not None:
            # A reconnect retry must not occupy a second audition slot, and it
            # reports the same validity the first attempt recorded.
            return {"impression_id": key, "item_id": item, "event": event,
                    "generation": row["generation"], "recorded": False, "counted": saved}
        selectable, counted = _selection(db, item)
        if not selectable:
            raise BusinessError("该片段不在现行签发范围内，不能凭原单补选")
    saved = db.execute("INSERT OR IGNORE INTO responses(impression,item,event,counted) VALUES (?,?,?,?)",
                       (key, item, event, int(counted))).rowcount == 1
    stored = counted if saved else bool(_saved(db, key, item, event))
    return {"impression_id": key, "item_id": item, "event": event,
            "generation": row["generation"], "recorded": saved, "counted": stored}


def aggregate(db, generation):
    impressions = db.execute("SELECT COUNT(*) FROM impressions WHERE generation=?", (generation,)).fetchone()[0]
    events = Counter({row[0]: row[1] for row in db.execute(
        "SELECT event,COUNT(*) FROM responses JOIN impressions ON impressions.id=responses.impression "
        "WHERE generation=? AND counted=1 GROUP BY event ORDER BY event", (generation,))})
    return {"generation": generation, "impressions": impressions, "events": dict(events)}
