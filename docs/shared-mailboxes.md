# Shared Gmail and Microsoft mailboxes

Harvey can keep several native mailboxes in one installation. All enabled,
connected senders participate in every campaign. Each prospect sequence is assigned
once before approval; follow-ups and replies stay with that mailbox.

## Upgrade an existing installation

Stop both the heartbeat and dashboard before upgrading state. Back up `.env`,
`harvey.local.yaml`, `skills/`, and `data/` privately. Then run:

```sh
harvey mailboxes migrate
```

The upgrade snapshots the old SQLite database, preserves suppression/history,
and uses `data/harvey-mailboxes-v1.db`. The old `data/harvey.db` becomes a guard
that prevents an old Harvey binary from opening a second active database. Keep
that guard. An interrupted upgrade leaves a pending marker and must be resumed
with the same command before starting Harvey. Unrecognized state is preserved
for manual recovery.

The upgrade leaves sending paused. An imported mailbox needs identity verification;
ambiguous sender history remains for review. Never restore a pre-send database
snapshot after new deliveries: that can make delivered mail look unsent. Keep
sending paused and use a forward repair instead.

Fresh installations need no legacy upgrade. Their old database path is guarded
when state is initialized.

## Connect accounts

Open Settings → Mailboxes to add intended sender addresses, labels, signatures,
and daily limits. Choose Gmail or Microsoft 365 for each account. Connect opens
a local browser OAuth flow; finish it with the intended account. A different
signed-in identity is rejected. Connecting one account never replaces another
account's token. Account connection does not enable sending or bypass approval.

Existing Google desktop OAuth registration and Microsoft public-client registration
are reused. See the Gmail setup in the README and [Microsoft 365 setup](microsoft365.md).
Two accounts at the same provider can use the same registration. Different
Microsoft tenants can use named local auth profiles. For example, `OUTLOOK_B`
uses `OUTLOOK_B_M365_CLIENT_ID` and `OUTLOOK_B_M365_TENANT_ID` from the local
environment. `M365_LOOPBACK_PORT` optionally changes the local callback listener
(default `8766`, allowed `1024`–`65535`), for example `8769` if another local
application uses the default. A named profile can set
`OUTLOOK_B_M365_LOOPBACK_PORT`; absent or blank inherits the shared port.
Both authorization and code exchange use `http://localhost:<port>`.
Microsoft [ignores the port when matching localhost redirect URIs](https://learn.microsoft.com/en-us/entra/identity-platform/reply-url#localhost-exceptions),
so an existing native `http://localhost:8766` registration also covers `8769`
with the same host and path. Do not add duplicate registrations differing only
by port. Remote callback URLs are not supported.
Gmail profiles similarly use prefixed `GMAIL_CLIENT_ID` and
`GMAIL_CLIENT_SECRET`. Enter credentials locally, never in a public issue.

The Microsoft integration uses Microsoft 365 work accounts. Personal Outlook.com
accounts are not proven by this release.

CLI equivalents:

```sh
harvey mailboxes add --provider gmail --email sender-one@example.com --label 'Gmail 1'
harvey mailboxes add --provider gmail --email sender-two@example.com --label 'Gmail 2'
harvey mailboxes add --provider microsoft --email sender-three@example.com --label 'Outlook 1'
harvey mailboxes add --provider microsoft --email sender-four@example.com --label 'Outlook 2'
harvey mailboxes list
harvey mailboxes auth MAILBOX_ID
harvey mailboxes test MAILBOX_ID
harvey mailboxes pause MAILBOX_ID
harvey mailboxes resume MAILBOX_ID
harvey mailboxes disconnect MAILBOX_ID --pending-action cancel
```

Replace the example addresses with mailboxes you own. The CLI lists stable account
IDs. Client registrations, tokens, permissions and live provider acceptance remain
local setup steps; fake-provider tests cannot establish them.

## Inbox matching and sender allocation

Harvey examines the recipient domain's DNS MX records, including custom domains:

- Google-hosted recipients use an eligible Microsoft sender.
- Microsoft-hosted recipients use an eligible Gmail sender.

This is cross-provider on purpose: an inbox placement test showed each provider's
mail landing in spam at recipients on that same provider, and in the inbox at the
other one. The rule is checked again at send time (`harvey/inbox_matching.py`,
`harvey/mail_flow.py`), so a same-provider send is held, never delivered.
- Mixed or unsupported MX evidence is labeled unknown and uses the eligible shared pool.
- Temporary DNS failure is held for retry; NXDOMAIN and explicit null MX are held.
- A known host without matching account capacity is held, without changing providers.

Selection balances persisted sequence assignments and daily reservations. It respects
account warmup limits and the global daily cap. Daily reservation accounting uses UTC.
MX routing does not verify that an address exists; the existing verification gates
still apply.

From identity and matching evidence appear in the Outbox. A row without an assigned
sender cannot be approved while a shared sender pool exists. Updating a sender's
display name or signature returns affected unsent messages to review. A message that
may have been sent is held for reconciliation and is never automatically retried
or moved to another account.

## Shared reply and suppression rules

All tracked inboxes are read before sending. Pausing or disabling a sender keeps
reply monitoring active. If a tracked inbox cannot be read or fully handled, all
outgoing mail waits. Other inboxes continue to be checked. Recover the unread
account before disconnecting; pending mail must be dealt with explicitly.

Opt-outs, company-level reply stops, duplicate prevention and the global pause apply
to the whole installation. Provider message IDs and inbox checkpoints are scoped
to their mailbox so identical Gmail or Microsoft IDs cannot cross-link accounts.
The final eligibility check can stop mail before provider submission; it cannot
recall mail already submitted when a new reply arrives.

Existing single-mailbox SMTP and Instantly configurations remain supported. Their
multi-account routing is outside this feature. Keep human approval enabled while
connecting and checking the new accounts. Tests never send to prospects.
