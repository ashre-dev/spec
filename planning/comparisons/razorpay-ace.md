# ASHRE and Razorpay's Agentic Commerce Engine

*One-page comparison, 24 December 2026. Based on Razorpay's public docs (sources at the end); we have
not used their server. Figures about ACE are Razorpay's own.*

**In one line:** ACE is Razorpay's hosted marketplace, opened to AI agents over MCP. ASHRE is an open
protocol and registry that lets any agent find, verify and buy from vendors that run their own MCP
endpoint.

## Side by side

| | Razorpay ACE | ASHRE (v0.2) |
|---|---|---|
| Model | One company's marketplace | Open specification + neutral registry |
| Who runs the MCP server | Razorpay hosts one server for every brand | Each vendor runs its own endpoint |
| How a brand joins | Email Razorpay; store platforms such as Shopify and Fynd are connected | Publish a manifest, pass registry verification, meet the conformance requirements |
| Discovery | No public list; the server picks stores, or the agent filters by brand name | Registry query by category, country, currency; verified and healthy first, no sponsored ranking |
| Shopper identity | OAuth sign-in (mobile + OTP, PKCE, dynamic client registration) | None in the protocol; the access token is tied to a payment |
| Trust | Trust Razorpay; no signed quotes or receipts | Ed25519-signed quotes, receipts and callbacks, checked against registry-served keys |
| Payment path | Razorpay processes every payment; Razorpay entities are merchant of record for bills and gift-card baskets | ASHRE is never in the payment path; the buyer pays the vendor's own PSP account |
| Catalog browsing | Free | Paid per vendor (HTTP 402, a few cents) |
| Cart and checkout | Cart, coupons, delivery check by pincode, one payment across up to 25 stores | Signed, price-locked quote, reservation, checkout per vendor |
| Approval | UPI PIN in the shopper's app for every payment | Explicit human approval before any purchase payment (ASHRE-SEC-001) |
| After the order | Poll `get_order_status`; returns handled by each merchant | `order_status` plus signed status callbacks |
| Catalog changes | Live queries only | Versioned change feed, digest, deprecation with successors, price lock |
| Scope | India, UPI, Razorpay | Any agent, any payment rail |
| Status | In production; 5,000+ brands claimed | Spec + reference implementation; demo vendors, simulator payments, no hosted registry |

## What they share

MCP over Streamable HTTP (even the same `Mcp-Session-Id` handshake), similar tools (`search_products`
by name; product details, checkout and order status by purpose), idempotency keys, one order per
merchant, refunds when part of a basket fails, and a human approving every payment.

## What ACE does better today

- **Distribution with no vendor effort.** Brands never run anything; Razorpay implemented it once.
- **Shopping comfort.** Free browsing, a real cart, coupons, delivery checks, one payment for many stores.
- **Shopper sign-in** using MCP's standard authorization stack.
- **It is live**, with real money.

## What ASHRE does that ACE does not

- **Open discovery:** any vendor, any registry operator, no paid ranking.
- **Verifiable trust:** signatures an agent can check without trusting the operator.
- **No middleman in the money:** no cut, the vendor is paid directly.
- **A catalog lifecycle:** changes, successors and price locks that keep orders working.
- **Testability:** 158 numbered requirements and a conformance kit for live vendors.
- **Independence** from any one company, country or rail.

## Why the designs differ

When one company is the operator, the payment processor and the merchant list, trust is implicit:
you trust Razorpay. ASHRE's extra machinery (verification, signatures, conformance) only pays off
when there are many operators who have no reason to trust each other. That is ASHRE's bet.

## What this means for ASHRE

1. **Vendors should not have to build an MCP server.** ACE shows that one implementation can serve
   thousands of merchants. ASHRE should support hosted operators, so a commerce platform or payment
   provider can run endpoints for all its merchants.
2. **Consider free search and paid quotes**, since free browsing is what agents get elsewhere.
3. **Adopt MCP authorization** as an option for shopper identity.
4. **Add Razorpay's regular payments API as a UPI rail.** That is separate from ACE and fits ASHRE's
   direct-to-vendor payments.

These are taken up in [the v0.3 plan](../v0.3-plan.md).

## Sources

- Overview: https://razorpay.com/docs/payments/agentic-commerce-engine
- Connect: https://razorpay.com/docs/payments/agentic-commerce-engine/connect.md
- Identity and sign-in: https://razorpay.com/docs/payments/agentic-commerce-engine/identity-and-sign-in.md
- Cart and checkout: https://razorpay.com/docs/payments/agentic-commerce-engine/cart-and-checkout.md
- Payments: https://razorpay.com/docs/payments/agentic-commerce-engine/payments.md
- Post-order: https://razorpay.com/docs/payments/agentic-commerce-engine/post-order.md
- D2C e-commerce and tools: https://razorpay.com/docs/payments/agentic-commerce-engine/d2c-ecom.md
- FAQs: https://razorpay.com/docs/payments/agentic-commerce-engine/faqs.md
