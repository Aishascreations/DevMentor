import os
import joblib
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api/ml", tags=["Custom ML Classifier"])

MODEL_PATH = os.path.join(os.path.dirname(__file__), "..", "ml_models", "devmentor_cs_classifier.pkl")
bundle = joblib.load(MODEL_PATH) if os.path.exists(MODEL_PATH) else None


class ClassifyRequest(BaseModel):
    text: str


@router.post("/classify")
async def classify_prompt(req: ClassifyRequest):
    if not bundle or not req.text.strip():
        return {"topic": "General Computer Science", "difficulty": "Medium", "confidence": 0.0}

    topic_model = bundle["topic_model"]
    diff_model = bundle["difficulty_model"]

    topic_probs = topic_model.predict_proba([req.text])[0]
    max_prob = float(topic_probs.max())
    predicted_topic = str(topic_model.classes_[topic_probs.argmax()])

    # Confidence threshold fallback for unseen/out-of-distribution topics
    if max_prob < 0.45:
        predicted_topic = "General Computer Science"

    predicted_difficulty = str(diff_model.predict([req.text])[0])

    return {
        "topic": predicted_topic,
        "difficulty": predicted_difficulty,
        "confidence": round(max_prob * 100, 1),
    }
