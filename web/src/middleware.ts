import { clerkMiddleware, createRouteMatcher } from "@clerk/nextjs/server";
import { NextResponse } from "next/server";
import { resolveAdmin, type AdminClaims } from "@/lib/admin-auth";

const isPublicRoute = createRouteMatcher([
  "/",
  "/about",
  "/demo",
  "/pricing(.*)",
  "/canada",
  "/blog(.*)",
  "/api/newsletter(.*)",
  "/changelog",
  "/privacy(.*)",
  "/subprocessors",
  "/terms",
  "/security",
  "/faq",
  "/login",
  // Public "how to use it" hub (all four access methods + steps).
  "/connect",
  // Pre-signup desktop-app download / trial-capture page.
  "/download",
  // Stripe redirects new purchasers here before they have an account
  "/success",
  "/sign-in(.*)",
  "/sign-up(.*)",
  "/api/webhooks(.*)",
  "/api/stripe(.*)",
  "/api/clerk(.*)",
  "/api/health",
  "/api/auth(.*)",
  "/api/debug(.*)",
  "/api/license(.*)",
  // License validation for the MCP server's per-request gate: authenticated by
  // the license key in the body (not a Clerk session), same as /api/usage.
  // MUST be public — the connector calls it unauthenticated to enforce active
  // licenses; if Clerk blocks it, enforcement fails closed and refuses everyone.
  "/api/validate(.*)",
  "/api/cron(.*)",
  // MCP server telemetry: usage tracking + setup verification. The server
  // authenticates by license key in the body, not a Clerk session — without
  // this, Clerk bounced these POSTs to sign-in and tool_usage stayed empty.
  "/api/usage(.*)",
  // Desktop-app download redirect: records the click then 302s to the GitHub asset.
  "/api/download(.*)",
  // No-credit-card trial start: anonymous visitors (no account yet) POST their
  // email to mint a tracked trial before downloading. Validates + rate-limits
  // itself; without this Clerk 404s the anonymous POST.
  "/api/trial(.*)",
  // Local desktop-app activation heartbeat: the app authenticates by license key
  // in the body (validated server-side), not a Clerk session — same as /api/usage.
  "/api/app(.*)",
  // Cross-app pairing: issue (Clerk-or-license), redeem (peer product), status (license).
  "/api/link(.*)",
  // Allocation-profile broker: the MCP connector authenticates by license key in
  // the body/query (validated server-side), not a Clerk session — same as /api/usage.
  "/api/allocations(.*)",
  "/api/unsubscribe(.*)",
  // Data-subject request intake (access/delete/correction/export). Anonymous
  // POST — validates + rate-limits itself; records to event_logs + alerts ops.
  "/api/privacy(.*)",
  "/api/oauth(.*)",
  // Remote MCP connector OAuth 2.1 AS: RFC 8414 metadata, DCR/token/client-info
  // endpoints, and the consent page (which handles Clerk auth client-side).
  "/.well-known(.*)",
  "/api/oauth2(.*)",
  "/oauth(.*)",
  "/api/setup(.*)",
  "/setup-wizard(.*)",
  "/setup(.*)",
  // Dashboard supports a signed-out "legacy license key" mode (?key=LK-...);
  // the page itself renders sign-in prompts for visitors without a key.
  "/dashboard(.*)",
]);

const isAdminRoute = createRouteMatcher(["/admin(.*)", "/api/admin(.*)"]);

// The "Connect AccountingQB" consent page. Must exist for signed-out visitors —
// send them through sign-in/sign-up and back to the SAME authorize URL (query
// intact), rather than Clerk's default protect-rewrite-to-404.
const isLinkAuthorize = createRouteMatcher(["/link/authorize"]);

export default clerkMiddleware(async (auth, req) => {
  // Admin routes require admin role
  if (isAdminRoute(req)) {
    const { userId, sessionClaims } = await auth();

    if (!userId) {
      return NextResponse.redirect(new URL("/sign-in", req.url));
    }

    // Read the role from the SESSION TOKEN (no Clerk API call) — see
    // resolveAdmin(); falls back to one getUser() only if the token isn't
    // configured with the metadata claim yet. needEmail=false: the gate never
    // fetches on /api/admin routes once the token is configured.
    const { role } = await resolveAdmin(
      userId,
      sessionClaims as AdminClaims,
      false,
    );

    if (role !== "admin") {
      return NextResponse.redirect(new URL("/dashboard", req.url));
    }
  }
  // Cross-app link consent: redirect signed-out users to sign-in, returning here.
  else if (isLinkAuthorize(req)) {
    const { userId, redirectToSignIn } = await auth();
    if (!userId) {
      return redirectToSignIn({ returnBackUrl: req.url });
    }
  }
  // Other protected routes just need authentication
  else if (!isPublicRoute(req)) {
    await auth.protect();
  }
});

export const config = {
  matcher: ["/((?!.*\\..*|_next).*)", "/", "/(api|trpc)(.*)"],
};
