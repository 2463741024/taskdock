import os
import secrets

from flask import jsonify, render_template, request, session
from plugin_web import plugin_app

from .summary import MAX_TEXT, extract_summary, ollama_summary, valid_model


def create_app(hub):
    app = plugin_app(__name__, hub, "taskdock_ai_summarizer", max_content_length=65536)
    configured_models = tuple(
        model.strip()
        for model in os.environ.get("TASKDOCK_AI_SUMMARIZER_LOCAL_MODELS", "").split(",")
    )
    approved_models = tuple(dict.fromkeys(configured_models)) if all(
        valid_model(model) for model in configured_models
    ) else ()

    @app.get("/")
    def home():
        session.setdefault("token", secrets.token_urlsafe(32))
        return render_template("index.html", token=session["token"], max_text=MAX_TEXT,
                               approved_models=approved_models)

    @app.post("/api/summarize")
    def summarize():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or type(data.get("use_ollama", False)) is not bool:
            return jsonify(error="请求参数无效。"), 400
        text = data.get("text")
        try:
            fallback = extract_summary(text)
            text.encode("utf-8")
        except ValueError:
            return jsonify(error=f"请输入有效文本，最多 {MAX_TEXT} 字符。"), 400
        if not data.get("use_ollama"):
            return jsonify(summary=fallback, method="extractive")
        model = data.get("model")
        if not valid_model(model):
            return jsonify(error="请输入有效的本地模型名称或标签。"), 400
        if not approved_models:
            return jsonify(error="部署未启用 Ollama 摘要。"), 403
        if model not in approved_models:
            return jsonify(error="该模型未获部署批准。"), 403
        summary = ollama_summary(text, model)
        if summary is None:
            return jsonify(summary=fallback, method="extractive", reason="ollama_unavailable")
        return jsonify(summary=summary, method="ollama")

    @app.errorhandler(413)
    def body_too_large(_error):
        return jsonify(error="请求内容过长。"), 413

    return app
