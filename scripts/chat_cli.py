"""
Local chat REPL for the bot (no WhatsApp). Run from the project root:

    GEMINI_API_KEY=... python scripts/chat_cli.py

Env: GEMINI_API_KEY (needed for AI paths). Everything else is optional: the DB is a local
sqlite file (local_chat.db); a non-sqlite DATABASE_URL is ignored so production is never touched.
Redis is optional (falls back to in-memory); WhatsApp sending is not used.
Commands: !btn <id> / !list <row_id> simulate a button press / list selection, !quit exits.
"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")  # Windows console can't print the app's emoji logs otherwise
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not os.getenv("DATABASE_URL", "").startswith("sqlite"):
    os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(ROOT, "local_chat.db").replace("\\", "/")
os.environ["FLASK_ENV"] = "development"
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:1")  # unreachable -> in-memory fallback

from src.app import app  # noqa: E402  (web role: no scheduler is started)
from src.models.database import db, User  # noqa: E402
from src.routes.webhook import handle_button_click  # noqa: E402
from src.services.agent_service import handle_user_input  # noqa: E402

PHONE = "972500000000"


def show(reply):
    if not reply:
        print("(no reply)")
        return
    if isinstance(reply, str):
        reply = {"text": reply}
    print(reply.get("text", ""))
    for b in reply.get("buttons") or []:
        print(f"[{b['id']}] {b['title']}")
    lst = reply.get("list")
    if lst:
        print(f"-- list: {lst['button']} --")
        for r in lst["rows"]:
            print(f"[{r['id']}] {r['title']}" + (f" - {r['description']}" if r.get("description") else ""))


def main():
    with app.app_context():
        db.create_all()
        user = User.query.filter_by(phone_number_hash=_hash(PHONE)).first()
        if not user:
            user = User()
            user.phone_number = PHONE
            db.session.add(user)
            db.session.commit()
        print("Local chat. !btn <id> to press a button, !quit to exit.")
        while True:
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line == "!quit":
                break
            if line.startswith("!btn ") or line.startswith("!list "):
                show(handle_button_click(user.id, line.split(" ", 1)[1].strip()))
            else:
                show(handle_user_input(user, text=line))


def _hash(value):
    from src.services.encryption import encryption_service
    return encryption_service.hash_for_search(value)


if __name__ == "__main__":
    main()
