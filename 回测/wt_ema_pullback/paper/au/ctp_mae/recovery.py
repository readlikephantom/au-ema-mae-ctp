"""Account identity and flat-start checks."""
import hashlib
import json



def account_key(settings):
    identity = [settings[k] for k in ("environment", "trade_front", "broker_id", "user_id")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def flat(positions):
    return all(positions.get(side, {}).get(field) == 0
               for side in ("long", "short") for field in ("prevol", "newvol"))


