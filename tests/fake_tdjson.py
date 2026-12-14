"""tdjson falso que imita o TDLib real: mudo até a 1ª requisição; máquina de estados de login."""

import json


def _auth(state):
    return {"@type": "updateAuthorizationState", "authorization_state": {"@type": state}}


class FakeTdjson:
    def __init__(self, code_errors=0, phone_error=None, stall_after_params=False):
        self.q: list[dict] = []
        self.sent: list[dict] = []
        self.started = False
        self.code_errors = code_errors
        self.phone_error = phone_error
        self.stall = stall_after_params

    def td_execute(self, raw):
        return None

    def td_create_client_id(self):
        return 1

    def _ok(self, extra, **kw):
        self.q.append({"@type": "ok", "@extra": extra, **kw})

    def _err(self, extra, text):
        code, _, msg = text.partition(" ")
        self.q.append({"@type": "error", "code": int(code), "message": msg, "@extra": extra})

    def td_send(self, cid, raw):
        req = json.loads(raw)
        self.sent.append(req)
        extra, kind = req.get("@extra"), req["@type"]
        if not self.started:  # só agora o TDLib real começa a falar
            self.started = True
            self.q.append(_auth("authorizationStateWaitTdlibParameters"))
        if kind == "setTdlibParameters":
            self._ok(extra)
            if not self.stall:
                self.q.append(
                    {"@type": "updateConnectionState", "state": {"@type": "connectionStateReady"}}
                )
                self.q.append(_auth("authorizationStateWaitPhoneNumber"))
        elif kind == "setAuthenticationPhoneNumber":
            if self.phone_error:
                self._err(extra, self.phone_error)
            else:
                self._ok(extra)
                self.q.append(_auth("authorizationStateWaitCode"))
        elif kind == "checkAuthenticationCode":
            if self.code_errors > 0:
                self.code_errors -= 1
                self._err(extra, "400 PHONE_CODE_INVALID")
            else:
                self._ok(extra)
                self.q.append(_auth("authorizationStateWaitPassword"))
        elif kind == "checkAuthenticationPassword":
            self._ok(extra)
            self.q.append(_auth("authorizationStateReady"))
        elif kind == "getOption":
            self._ok(extra)
        elif kind == "logOut":
            self._ok(extra)
            self.q.append(_auth("authorizationStateLoggingOut"))
            self.q.append(_auth("authorizationStateClosed"))

    def td_receive(self, timeout):
        return json.dumps(self.q.pop(0)).encode() if self.q else None
