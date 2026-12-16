"""One-time interactive consent. Run on an operator workstation: python -m src.bootstrap_auth"""
from google_auth_oauthlib.flow import InstalledAppFlow

from src.config import get_infra_cfg, get_security_cfg
from src.google_auth import required_scopes, write_private


def main() -> None:
    cfg, infra = get_security_cfg(), get_infra_cfg()
    scopes = required_scopes(cfg)
    flow = InstalledAppFlow.from_client_secrets_file(infra.google_credentials_path, scopes)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if set(creds.scopes or []) != set(scopes):  # granular consent: user may untick scopes
        raise SystemExit("Granted scopes differ from required scopes; token NOT saved.")
    write_private(infra.google_token_path, creds.to_json())
    print("Token saved with scopes:", *sorted(creds.scopes), sep="\n  ")


if __name__ == "__main__":
    main()
