# Connect the Salesforce and HubSpot MCP servers

The skills marked **MCP** in the [README](../README.md#skills-by-persona) read your
CRM through the vendors' own hosted MCP servers. Connect once and Claude can run
them. Every request runs as the person who signed in and can only
see what that person can see.

**Start with a sandbox or test account.** Never commit a client secret.

## Salesforce: `sobject-reads`

This is Salesforce's read-only server. Don't use `headless-360`: Salesforce
retires that beta on March 8, 2027. Prefer `sobject-reads` over `sobject-all`,
which can also change and delete records.

You need a Salesforce admin with the **Manage Headless Toolkit** permission set.
A production org also needs usage-based billing turned on. Ask your Salesforce
account executive what these calls cost before you roll this out.

1. **Turn the server on.** Setup > API Catalog > **MCP Servers** >
   `sobject-reads`. It can take a couple of minutes.
2. **Register Claude as an agent** in the **Headless Toolkit App**, following
   Salesforce's
   [Prepare Your Org](https://help.salesforce.com/s/articleView?id=platform.headless_toolkit_app_org_prep.htm&type=5)
   and
   [Register Third-Party Agents](https://help.salesforce.com/s/articleView?id=platform.headless_toolkit_app_register_third_party_agents.htm&type=5).
   Older guides say to create an External Client App by hand; new connections
   can't use that any more. For the redirect URL, enter:
   - Claude Code: `http://localhost:8765/callback`
   - claude.ai or the desktop app: `https://claude.ai/api/mcp/auth_callback`
3. **Copy the consumer key and secret** from the registered agent.
4. **Connect.** In Claude Code (it asks for the secret, so it stays out of your
   shell history):

   ```bash
   claude mcp add --transport http --client-id YOUR_CONSUMER_KEY --client-secret --callback-port 8765 salesforce https://api.salesforce.com/platform/mcp/v1/sandbox/platform/sobject-reads
   ```

   In claude.ai or the desktop app, add a custom connector with the same URL, key
   and secret.
5. **Sign in.** In Claude Code, run `/mcp`, choose `salesforce`, then
   Authenticate.

| Org | URL |
|---|---|
| Sandbox | `https://api.salesforce.com/platform/mcp/v1/sandbox/platform/sobject-reads` |
| Production | `https://api.salesforce.com/platform/mcp/v1/platform/sobject-reads` |
| Production, My Domain login only | `https://api.salesforce.com/platform/mcp/v1/d/YOUR_DOMAIN/platform/sobject-reads` |

**Test it:** ask Claude to "count open opportunities in Salesforce".

## HubSpot

**claude.ai or the desktop app:** use HubSpot's built-in connector for Claude.
There is nothing to create.

**Claude Code:**

1. In HubSpot, go to **Development > MCP Connectors > Create MCP connector** and
   set the redirect URL to `http://localhost:8766/callback`.
2. Connect with the client ID and secret it gives you:

   ```bash
   claude mcp add --transport http --client-id YOUR_CLIENT_ID --client-secret --callback-port 8766 hubspot https://mcp.hubspot.com
   ```
3. Run `/mcp`, choose `hubspot`, then Authenticate.

HubSpot's server can write as well as read. The skills only call read tools, but
that is an instruction to Claude, not a technical block. When HubSpot asks which
permissions to grant, allow **read access only**, and don't set Claude to
auto-approve its `manage_*` tools.

**Test it:** ask Claude to "count HubSpot tickets created yesterday".

## What stays on scripts

- **Scheduled jobs.** Both vendors' MCP servers need a signed-in user, so cron and
  CI use each skill's script.
- **Healthcare skills.** Their scripts strip patient details *before* Claude sees
  the data. Over MCP, Claude would receive the raw records first. Don't run them
  that way.
- **`salesforce-org-limits-monitor` and `salesforce-automation-monitor`.** They read
  platform usage and job status, which `sobject-reads` doesn't offer.
- **`hubspot-email-performance-digest`.** HubSpot's MCP tools give email totals for the
  whole account, but don't document results for each email sent.
- **`hubspot-form-and-list-health`.** HubSpot's MCP tools don't document any access to
  forms or form submissions.
- **Amount changes and close-date pushes in `hubspot-deal-movement`.** They need change
  history, which HubSpot's MCP server doesn't offer.

## HubSpot stage dates

`hubspot-deal-movement`, `hubspot-lost-deal-patterns` and `hubspot-lead-funnel-leakage`
read the date each record entered or left a stage. HubSpot needs a Professional or
Enterprise plan for these, and leaves them **off by default for new pipelines and
stages**. An admin can turn them on; see HubSpot's guide to
[stage calculated properties](https://knowledge.hubspot.com/properties/stage-calculated-properties).

## Keep an eye on call volume

Every query counts against your org's daily API limit. Most Salesforce skills make
fewer than 30 calls per run. `salesforce-event-roi` can make more, because it checks
each event separately, and so can any skill on a large org.

HubSpot searches return at most 200 records per page and 10,000 per search, and count
against your account's API limits too. `hubspot-lead-funnel-leakage` runs the most
searches, because it counts each lifecycle stage separately.

## If it doesn't connect

- **404 from Salesforce:** the server isn't on yet, or a sandbox is using the
  production URL (or the reverse).
- **Invalid client ID:** a new Salesforce app can take up to 30 minutes to work.
- **Signed in, but every Salesforce call fails:** the app must issue JWT-based
  access tokens.
- **Redirect error:** the redirect URL must match exactly, including the port.

## Vendor docs

- [Salesforce hosted MCP servers](https://developer.salesforce.com/docs/platform/hosted-mcp-servers) and [wiki](https://github.com/forcedotcom/mcp-hosted/wiki)
- [HubSpot MCP server](https://developers.hubspot.com/docs/apps/developer-platform/build-apps/integrate-with-the-remote-hubspot-mcp-server) and [its tools](https://developers.hubspot.com/docs/apps/developer-platform/build-apps/remote-mcp-server-tools)
