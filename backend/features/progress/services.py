from firebase_admin import firestore
from security.firebase_admin_config import db

WEAK_THRESHOLD = 70

def calculate_percentage(score, total):
    if total == 0:
        return 0
    return (score / total) * 100

# function to save quiz attempts to Firestore, including percentage calculation and timestamp
def save_quiz_attempt(user_id, topic, score, total_questions,
                      questions=None, answers=None, incorrect=None,
                      schema_version=None):
    percentage = calculate_percentage(score, total_questions)

    firestore_attempt = {
        "user_id": user_id,
        "topic": topic,
        "score": score,
        "total_questions": total_questions,
        "percentage": percentage,
        "timestamp": firestore.SERVER_TIMESTAMP
    }

    if questions is not None:
        firestore_attempt["questions"] = questions
    if answers is not None:
        firestore_attempt["answers"] = answers
    if incorrect is not None:
        firestore_attempt["incorrect"] = incorrect
    # Only contract-validated callers stamp this; /submit-quiz stays unchanged
    if schema_version is not None:
        firestore_attempt["schema_version"] = schema_version

    db.collection("quiz_attempts").add(firestore_attempt)

    response_attempt = {
        "user_id": user_id,
        "topic": topic,
        "score": score,
        "total_questions": total_questions,
        "percentage": percentage
    }

    return response_attempt


def get_quiz_attempts(user_id, topic=None, start_date=None, end_date=None,
                      sort_by="timestamp", order="desc", page=1, per_page=10):
    query = db.collection("quiz_attempts").where("user_id", "==", user_id)

    if topic:
        query = query.where("topic", "==", topic)

    if start_date:
        query = query.where("timestamp", ">=", start_date)

    if end_date:
        query = query.where("timestamp", "<=", end_date)

    # Fetch all matching docs to get total count (Firestore has no native count+paginate)
    all_docs = list(query.stream())

    # Sort in Python (Firestore compound queries with inequality filters are limited)
    reverse = order == "desc"
    if sort_by in ("score", "percentage", "timestamp"):
        all_docs.sort(key=lambda d: d.to_dict().get(sort_by, 0) or 0, reverse=reverse)
    else:
        all_docs.sort(key=lambda d: d.to_dict().get("timestamp", 0) or 0, reverse=reverse)

    total = len(all_docs)
    start = (page - 1) * per_page
    end = start + per_page
    page_docs = all_docs[start:end]

    results = []
    for doc in page_docs:
        attempt = doc.to_dict()
        attempt["id"] = doc.id
        # Convert Firestore timestamp to ISO string for JSON serialization
        if attempt.get("timestamp") and hasattr(attempt["timestamp"], "isoformat"):
            attempt["timestamp"] = attempt["timestamp"].isoformat()
        results.append(attempt)

    return {
        "attempts": results,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page if per_page else 1,
    }


def get_quiz_attempt_by_id(attempt_id):
    doc = db.collection("quiz_attempts").document(attempt_id).get()
    if not doc.exists:
        return None
    attempt = doc.to_dict()
    attempt["id"] = doc.id
    if attempt.get("timestamp") and hasattr(attempt["timestamp"], "isoformat"):
        attempt["timestamp"] = attempt["timestamp"].isoformat()
    return attempt


def analyze_performance(attempts):
    topic_scores = {}

    for attempt in attempts:
        topic = attempt["topic"]

        if topic not in topic_scores:
            topic_scores[topic] = []

        topic_scores[topic].append(attempt["percentage"])

    results = []

    for topic, scores in topic_scores.items():
        avg = sum(scores) / len(scores)

        results.append({
            "topic": topic,
            "average_score": round(avg, 2),
            "is_weak": avg < WEAK_THRESHOLD
        })

    return results


def get_user_stats(user_id):
    # 1-doc read of the nightly mart precompute (DE-6); None means no
    # precompute yet (new user, or before the first nightly run) and
    # tells the caller to fall back to the live scan.
    doc = db.collection("user_stats").document(user_id).get()
    if not doc.exists:
        return None
    return doc.to_dict().get("topics")

# ------------------------
# SCRUM-18 Logic
# ------------------------

def get_total_study_time(sessions):
    return sum(session["duration_minutes"] for session in sessions)


def get_study_summary(sessions):
    topic_time = {}

    for session in sessions:
        if session["topic"] not in topic_time:
            topic_time[session["topic"]] = 0

        topic_time[session["topic"]] += session["duration_minutes"]

    return topic_time