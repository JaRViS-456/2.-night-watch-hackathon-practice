from dataclasses import dataclass


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict


class ApiError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.reply = Reply(status, {"error": code})


def ack() -> Reply:
    return Reply(200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
