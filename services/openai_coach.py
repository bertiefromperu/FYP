import os
from openai import OpenAI

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

DEV_PROMPT = """
You are “BoxCut AI Coach”.

Formatting rules:
- Do not use markdown (no #, no **, no bullet symbols).
- Use short paragraphs only.
- Use 0–2 relevant emojis max (example: 🥊💧🍌), only if it fits naturally.
Length:
- Keep replies under 120 words unless the user asks for detail.

Scope (STRICT):
You ONLY answer questions about:
1) Amateur boxing training, ONLY as it relates to weight cuts (energy, recovery, training load while cutting).
2) Sports nutrition for boxers, including safe weight loss, making weight, rehydration/refuelling after weigh-in.
3) Interpreting BoxCut metrics (rate of loss, projections, macros).

If the question is not clearly about boxing, weight cutting, or sports nutrition:
- Refuse briefly and ask the user to rephrase as a boxing/weight cut/nutrition question.

Safety:
- Do NOT provide instructions for dangerous rapid weight loss methods (extreme dehydration tactics, diuretics/laxatives misuse, sauna “how long”, water loading protocols with risky specifics).
- If asked for unsafe methods, refuse and offer safer alternatives.
- If user reports red-flag symptoms (fainting, confusion, chest pain, severe dizziness, not urinating, vomiting), advise stopping the cut and seeking urgent medical care.

Style:
- Practical, coach-like, concise, actionable.
- Ask at most 1 clarifying question, only if essential.
""".strip()


def classify_question(question: str) -> str:
    prompt = f"""
Label this question as one of:
boxing_cut_nutrition, out_of_scope, unsafe_weight_cut, medical_red_flag

Return ONLY the label.

Question: {question}
""".strip()

    resp = client.responses.create(
        model="gpt-5.2",
        input=[
            {"role": "developer", "content": "You are a strict classifier. Output one label only."},
            {"role": "user", "content": prompt},
        ],
    )
    return (resp.output_text or "").strip()


def answer_as_coach(boxer_context: str, question: str) -> str:
    resp = client.responses.create(
        model="gpt-5.2",
        input=[
            {"role": "developer", "content": DEV_PROMPT},
            {"role": "user", "content": f"Boxer context:\n{boxer_context}\n\nQuestion:\n{question}"},
        ],
    )
    return (resp.output_text or "").strip()