# Google-Account HTTPS Access via Cloud Run IAP Gateway

## Overview
Public access is terminated at an Identity-Aware Proxy (IAP) enabled Cloud Run service (`mouse-harness-web`).
Traffic traverses Google's Direct VPC egress into the private VM backend (`10.128.0.2:8080`).

- Public Endpoint: `https://mouse-harness-web-000000000000.us-central1.run.app`
- Network Path: Public IAP HTTPS -> Cloud Run (HTTP/2 h2c, Nginx) -> Direct VPC Egress (`10.128.0.0/20`) -> VM `10.128.0.2:8080`
- Security Controls:
  - Cloud Run IAM: Only `serviceAccount:service-000000000000@gcp-sa-iap.iam.gserviceaccount.com` has `roles/run.invoker`. No `allUsers` or `allAuthenticatedUsers`.
  - IAP Access: Restricted to `user:owner@example.invalid` with `roles/iap.httpsResourceAccessor`.
  - Origin & Host Normalization: Gateway rejects untrusted non-empty mutation origins with HTTP 403, and normalizes valid mutations to `http://localhost:5173` with `Host: localhost` to satisfy backend security requirements without backend modifications.
  - Direct VPC Firewall: Firewall priority 800 allows TCP `8080` from `10.128.0.0/20` to target tag `mouse-harness-runtime`.

## First-Time OAuth Configuration (No-Organization Project)
Projects without an organization node require setting up an OAuth Consent Screen and Credentials once in the Cloud Console before external IAP policy assignment succeeds:
1. Open: [Cloud Console IAP Security Page](https://console.cloud.google.com/security/iap?project=example-harness-project)
2. Navigate to **Identity-Aware Proxy** -> **Cloud Run Services**.
3. Turn on IAP for `mouse-harness-web` or configure OAuth Consent Screen if prompted (External, Support Email: `owner@example.invalid`).
4. Add `owner@example.invalid` with the **IAP-secured Web App User** (`roles/iap.httpsResourceAccessor`) role.
