"""OpenAI-compatible stand-in provider for the portal smoke test (no real API calls)."""

import json
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()
REPLY = "pong from mock"


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "mock-1", "object": "model", "owned_by": "mock"}]}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    usage = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    base = {"id": "chatcmpl-mock", "created": int(time.time()), "model": body.get("model", "mock-1")}
    if not body.get("stream"):
        return {
            **base,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": REPLY},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    def events():
        chunk = {**base, "object": "chat.completion.chunk"}
        for i, word in enumerate(REPLY.split(" ")):
            delta = {"role": "assistant", "content": word} if i == 0 else {"content": " " + word}
            yield f"data: {json.dumps({**chunk, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n"
        yield f"data: {json.dumps({**chunk, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
        if (body.get("stream_options") or {}).get("include_usage"):
            yield f"data: {json.dumps({**chunk, 'choices': [], 'usage': usage})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9999, log_level="warning")
