# Slack (a client's workspace)

For routines that start when someone posts in one of a client's Slack channels: a question
in #support, a new lead in #sales. It reads through a small Slack app made in the client's
own workspace. That app can only read, and only the channels it's invited to.

This isn't Ringkeeper's own Slack for approvals and results, which is yours: that's under
**Settings › Notifications**.

## Making the app (one link)

1. In Ringkeeper, add **Slack** from the catalog and choose **Open it**. The link
   opens Slack's **Create New App** with everything filled in.
2. Pick the client's workspace and choose **Create**, then **Install to Workspace** and
   **Allow**. You need to be allowed to add apps there; if not, send the link to the
   client's Slack admin.
3. Copy the **Bot User OAuth Token** (it starts `xoxb-`) from **OAuth & Permissions** into
   the connection in Ringkeeper. The Test button says which workspace it reached.

The app is the client's own, made in their workspace and not shared through Slack's
Marketplace, so it keeps Slack's normal limits for reading channels.

## Invite it to each channel

The app reads only channels it's a member of. In Slack, open each channel a routine should
watch and type:

```
/invite @Ringkeeper
```

Until then, the routine's page says the app isn't in that channel, and how to invite it.

## What it can do

- **Read:** which workspace and app this is, the channels it can see, messages in channels
  it's in, and a member's name and email.
- **Change:** nothing. The app has no permission to post or edit, so nothing it does can set
  off a routine by itself.

## Routines

Choose **When something happens**, then **Someone posts in a Slack channel**, this
connection and the channel (`#support`). The channel is checked every 2 minutes. Each new
message starts one run, with `{{event.what}}` ("Anna Lee in #support: Can you help with the
export?"), `{{event.text}}`, `{{event.from}}`, `{{event.sender}}` (their email),
`{{event.channel}}` and `{{event.link}}`. Joins, leaves, edits and deletions aren't new
messages.

**Posted by** takes an email or `@acme.example`, and **It mentions** a word in the message.
**Check match** shows the channel's latest message and whether it would run.
