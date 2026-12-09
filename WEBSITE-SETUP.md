# Reports website: one-time setup

Puts client reports at `reports.<firm domain>` (for Impact: `reports.impact-realestate.com`) on Cloudflare's free plan. Each client gets a private link. It opens with no sign-in, and every visit counts in the hub. The code ships in the build (`web/site/`, `atlas site ...`). Setup needs only the firm's logins.

## What the person does (about 5 minutes)

In Claude's built-in browser (the panel on the right of the Claude desktop app; Claude opens it for them):

1. **Cloudflare:** make a free account at dash.cloudflare.com/sign-up, or sign in.
2. **The domain's DNS host:** sign in where the domain is managed. impact-realestate.com is on **Wix** (nameservers ns4/ns5.wixdns.net).

That's all. Claude does the rest.

## What Claude does

1. **Open both sign-in pages** in the built-in browser (`navigate`), and tell the person they only need to sign in.
2. **Create the API token.** In Cloudflare, go to My Profile, then API Tokens, then Create Token, then Custom token. Name it "Site Atlas". Give it these Account permissions:
   - **Cloudflare Pages: Edit**
   - **D1: Edit**
   Limit it to the firm's account. Copy the token, and the **Account ID** from the account home page sidebar.
3. **Save both keys** to the private keys file (`/mnt/project-files/.private/site-atlas-keys.env`), never to git or a page:
   ```
   CLOUDFLARE_API_TOKEN=...
   CLOUDFLARE_ACCOUNT_ID=...
   ```
4. **Set up the site** from `/mnt/project-files/site-atlas/engine`:
   ```
   python3 -m atlas site setup --domain reports.impact-realestate.com
   ```
   This creates the Pages project (`impact-site-reports`), the visit store (D1 `atlas-views`) and `SITE_ADMIN_KEY` (saved to the keys file), deploys the site and adds the custom domain. It prints the one DNS record to add. The environment needs network access to `api.cloudflare.com` and `registry.npmjs.org` (wrangler runs through npx).
5. **Add the DNS record at Wix.** Go to Domains, then the domain, then Manage DNS Records, then CNAME, then Add Record. Host name: `reports`. Value: `impact-site-reports.pages.dev`. Save.
6. **Check.** Within minutes, Cloudflare shows the domain as Active under Workers & Pages, then the project, then Custom domains. `https://reports.impact-realestate.com/` shows the Site Reports page.
7. **Move existing client copies** to website links. For each client copy on each hub card:
   ```
   python3 -m atlas site add reports/<id> --client "<client>" --custom reports/<id>/editions/<client-slug>.custom.json
   ```
   Then run `python3 -m atlas site deploy` and reply with the new links. From now on, "send this to a client" follows PLAYBOOK, Send to a client.

## Good to know

- **Cost:** $0. Unlimited page views, 100,000 tracked requests a day, 500 deploys a month.
- **Turn a link off:** run `atlas site off "<client>"`, then `atlas site deploy`.
- **Reads:** run `atlas site views` as part of every hub sync.
- **The token:** if it is ever lost, make a new one (step 2) and replace the line in the keys file. Nothing else changes.
