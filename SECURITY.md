# Security

## Reporting a problem

Please report a security problem privately, with the "Report a vulnerability" button on the Security tab of this
repository. Do not open a public issue for it. Do not include real API keys or passwords in a report.

## How the app is set up

- The only published port is the web page, bound to 127.0.0.1 (this computer). Do not put it on the internet and do
  not forward the port.
- There are no default passwords or keys. The first start creates random secrets in `.env`.
- Exchange API keys are stored encrypted with `PLATFORM_SECRETS_KEY` from your `.env`. Anyone who has both your `.env`
  and your Docker volumes can read them.
- Create Bybit keys without withdrawal permission and, if possible, limited to your IP address.
- Real-money trading is off until you switch it on. Deployments need limits, and there is a kill switch.
- Back up `.env`. Never commit or share it.

## Supported versions

Only the newest version gets fixes.
