from flask import Flask
from flask_cors import CORS
import os
from dotenv import load_dotenv

from observability.logging_config import configure_logging, get_logger

log = get_logger(__name__)


def create_app():
    # Load .env from project root
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    # Belt-and-braces: get_logger() already self-configures on import.
    configure_logging()

    app = Flask(__name__)

    @app.route("/api/health")
    def health():
        return {"status": "ok"}, 200

    cors_origins = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]
    # Dead since prod moved to the same-origin /api rewrite:
    # Hosting proxies /api/** so no Origin header is ever sent
    # and CORS never engages. Kept for the cross-origin path —
    # restore if a client calls Cloud Run direct (*.run.app).
    # frontend_url = os.environ.get("FRONTEND_URL")
    # if frontend_url and frontend_url not in cors_origins:
    #     cors_origins.append(frontend_url)

    # SCRUM-103. Work was overscoped in separate SCRUM-99 task, investigate commit e4889c5 for 103's ticket work 
    CORS(
        app,
        resources={
            r"/api/*": {
                "origins": cors_origins,  # Allow CORS for these origins
                "allow_headers": ["Authorization", "Content-Type"],
                "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            }
        },
        supports_credentials=True,
    )
    
    # Import feature routes
    try:
        from features.quizgen.routes import quiz_bp
        app.register_blueprint(quiz_bp, url_prefix="/api/quiz")
        log.info("Quiz feature loaded")
    except Exception as e:
        log.error("Quiz feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "quiz", "error": str(e),
        }})

    try:
        from features.summarizer.routes import summarizer_bp
        app.register_blueprint(summarizer_bp, url_prefix="/api/summarizer")
        log.info("Summarizer feature loaded")
    except Exception as e:
        log.error("Summarizer feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "summarizer", "error": str(e),
        }})

    try:
        from features.upload.routes import upload_bp, ocr_bp
        app.register_blueprint(upload_bp, url_prefix="/api/upload")
        app.register_blueprint(ocr_bp, url_prefix="/api/ocr")
        log.info("Upload feature loaded")
    except Exception as e:
        log.error("Upload feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "upload", "error": str(e),
        }})

    try:
        from features.progress.routes import progress_bp
        app.register_blueprint(progress_bp, url_prefix="/api/progress")
        log.info("Progress feature loaded")
    except Exception as e:
        log.error("Progress feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "progress", "error": str(e),
        }})

    try:
        from features.rooms.routes import rooms_bp
        app.register_blueprint(rooms_bp, url_prefix="/api/rooms")
        log.info("Rooms feature loaded")
    except Exception as e:
        log.error("Rooms feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "rooms", "error": str(e),
        }})

    try:
        from features.study_brief.routes import study_brief_bp
        app.register_blueprint(study_brief_bp, url_prefix="/api/study-brief")
        log.info("Study Brief feature loaded")
    except Exception as e:
        log.error("Study Brief feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "study_brief", "error": str(e),
        }})

    try:
        # /internal (not /api) — firebase.json rewrites only /api/**, so
        # this stays off the Hosting surface; OIDC verification in the
        # handler is the gate on the public run.app URL.
        from features.upload.tasks import tasks_bp
        app.register_blueprint(tasks_bp, url_prefix="/internal/tasks")
        log.info("Tasks feature loaded")
    except Exception as e:
        log.error("Tasks feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "tasks", "error": str(e),
        }})

    try:
        # Same /internal rationale as tasks_bp above — Cloud Scheduler's
        # OIDC token is the gate, not network placement.
        from features.progress.jobs import jobs_bp
        app.register_blueprint(jobs_bp, url_prefix="/internal/jobs")
        log.info("Jobs feature loaded")
    except Exception as e:
        log.error("Jobs feature failed to load", extra={"event": {
            "event_type": "feature_load_failed", "feature": "jobs", "error": str(e),
        }})

    return app

    


app = create_app()

if __name__ == "__main__":
    debug = os.environ.get("DEV_MODE", "true").lower() == "true"
    app.run(debug=debug)