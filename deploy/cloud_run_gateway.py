"""Deploy an IAP-secured Cloud Run Nginx gateway routing into the private backend VM."""
from __future__ import annotations

import time
from typing import Any, Dict
import httpx

from deploy.gce_deploy import _ensure_firewall_rule, _grant_project_iam

PROJECT_ID = "example-harness-project"
PROJECT_NUMBER = "000000000000"
REGION = "us-central1"
SERVICE_ID = "mouse-harness-web"
BACKEND_PRIVATE_IP = "10.128.0.2"
BACKEND_PORT = 8080
OWNER_EMAIL = "owner@example.invalid"
PUBLIC_ORIGIN = f"https://{SERVICE_ID}-{PROJECT_NUMBER}.{REGION}.run.app"
NGINX_IMAGE = (
    "docker.io/library/nginx@sha256:84ed8c0dd296c188bfc24ed506f46589e9285fb0b11cf3a04d91d524d3067e11"
)
GATEWAY_SA_NAME = "mouse-harness-gateway"
GATEWAY_SA_EMAIL = f"{GATEWAY_SA_NAME}@{PROJECT_ID}.iam.gserviceaccount.com"
IAP_SA_EMAIL = f"service-{PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com"


def _poll_google_lro(client: httpx.Client, base_url: str, op: Dict[str, Any], timeout: int = 300) -> Dict[str, Any]:
    start = time.time()
    current = op
    while not current.get("done"):
        if time.time() - start > timeout:
            raise TimeoutError(f"Timed out waiting for LRO: {current.get('name')}")
        time.sleep(2)
        op_name = current.get("name")
        poll_url = f"{base_url}/{op_name}" if not op_name.startswith("http") else op_name
        r = client.get(poll_url)
        r.raise_for_status()
        current = r.json()
    if "error" in current:
        raise RuntimeError(f"LRO failed: {current['error']}")
    return current


def build_nginx_conf(public_origin: str = PUBLIC_ORIGIN, backend_ip: str = BACKEND_PRIVATE_IP, backend_port: int = BACKEND_PORT) -> str:
    return f"""worker_processes 1;
events {{ worker_connections 1024; }}
http {{
    map_hash_bucket_size 128;
    map $http_origin $origin_allowed {{
        default 0;
        "" 1;
        "{public_origin}" 1;
    }}
    map $request_method $is_mutation {{
        default 1;
        GET 0;
        HEAD 0;
        OPTIONS 0;
    }}
    map "$is_mutation:$origin_allowed" $block_request {{
        "1:0" 1;
        default 0;
    }}
    map "$is_mutation:$http_origin" $normalized_origin {{
        "~^0:" "$http_origin";
        "1:" "";
        "1:{public_origin}" "http://localhost:5173";
        default "http://localhost:5173";
    }}
    server {{
        listen 8080;
        http2 on;
        client_max_body_size 0;
        client_body_timeout 3600s;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        if ($block_request = 1) {{
            return 403;
        }}
        location / {{
            proxy_http_version 1.1;
            proxy_buffering off;
            proxy_request_buffering off;
            proxy_max_temp_file_size 0;
            proxy_set_header Host localhost;
            proxy_set_header Origin $normalized_origin;
            proxy_set_header X-Forwarded-Host $host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Connection "";
            proxy_pass http://{backend_ip}:{backend_port};
        }}
    }}
}}
"""


def build_service_spec(public_origin: str = PUBLIC_ORIGIN, sa_email: str = GATEWAY_SA_EMAIL) -> Dict[str, Any]:
    nginx_conf = build_nginx_conf(public_origin)
    startup_cmd = f"cat <<'EOF' > /etc/nginx/nginx.conf\n{nginx_conf}\nEOF\nexec nginx -g 'daemon off;'"
    return {
        "ingress": "INGRESS_TRAFFIC_ALL",
        "iapEnabled": True,
        "template": {
            "serviceAccount": sa_email,
            "timeout": "3600s",
            "maxInstanceRequestConcurrency": 20,
            "scaling": {"minInstanceCount": 0, "maxInstanceCount": 2},
            "vpcAccess": {
                "egress": "PRIVATE_RANGES_ONLY",
                "networkInterfaces": [{
                    "network": "default",
                    "subnetwork": "default",
                    "tags": ["mouse-harness-gateway"],
                }],
            },
            "containers": [{
                "image": NGINX_IMAGE,
                "command": ["/bin/sh"],
                "args": ["-c", startup_cmd],
                "ports": [{"name": "h2c", "containerPort": 8080}],
                "resources": {"limits": {"cpu": "1", "memory": "256Mi"}, "cpuIdle": True},
            }],
        },
    }


def _ensure_service_account(client: httpx.Client) -> str:
    url = f"https://iam.googleapis.com/v1/projects/{PROJECT_ID}/serviceAccounts"
    r = client.get(url)
    if r.status_code == 200:
        for sa in r.json().get("accounts", []):
            if sa.get("email") == GATEWAY_SA_EMAIL:
                return GATEWAY_SA_EMAIL
    create_res = client.post(url, json={
        "accountId": GATEWAY_SA_NAME,
        "serviceAccount": {"displayName": "Mouse Harness Cloud Run Gateway"}
    })
    if create_res.status_code in (200, 409):
        return GATEWAY_SA_EMAIL
    create_res.raise_for_status()
    return GATEWAY_SA_EMAIL


def _enable_service(client: httpx.Client, service_name: str) -> None:
    url = f"https://serviceusage.googleapis.com/v1/projects/{PROJECT_NUMBER}/services/{service_name}:enable"
    r = client.post(url)
    r.raise_for_status()
    op = r.json()
    if not op.get("done") and "name" in op:
        _poll_google_lro(client, "https://serviceusage.googleapis.com/v1", op)


def _generate_service_identities(client: httpx.Client) -> None:
    for svc in ("run.googleapis.com", "iap.googleapis.com"):
        url = f"https://serviceusage.googleapis.com/v1beta1/projects/{PROJECT_NUMBER}/services/{svc}:generateServiceIdentity"
        res = client.post(url)
        res.raise_for_status()
        op = res.json()
        if not op.get("done") and "name" in op:
            _poll_google_lro(client, "https://serviceusage.googleapis.com/v1beta1", op)


def _ensure_ingress_firewall(client: httpx.Client) -> None:
    rule_name = "allow-gateway-to-backend-8080"
    rule = {
        "name": rule_name,
        "description": "Allow Cloud Run Direct VPC gateway to reach backend port 8080",
        "direction": "INGRESS",
        "priority": 800,
        "network": f"projects/{PROJECT_ID}/global/networks/default",
        "sourceRanges": ["10.128.0.0/20"],
        "targetTags": ["mouse-harness-runtime"],
        "allowed": [{"IPProtocol": "tcp", "ports": ["8080"]}],
    }
    _ensure_firewall_rule(client, rule_name, rule)


def _deploy_cloud_run(client: httpx.Client) -> Dict[str, Any]:
    base_url = f"https://run.googleapis.com/v2/projects/{PROJECT_ID}/locations/{REGION}/services"
    service_url = f"{base_url}/{SERVICE_ID}"
    body = build_service_spec()
    get_res = client.get(service_url)
    if get_res.status_code == 200:
        r = client.patch(service_url, json=body)
    elif get_res.status_code == 404:
        r = client.post(f"{base_url}?serviceId={SERVICE_ID}", json=body)
    else:
        get_res.raise_for_status()
        return {}
    r.raise_for_status()
    op = r.json()
    if not op.get("done") and "name" in op:
        _poll_google_lro(client, "https://run.googleapis.com/v2", op)
    out = client.get(service_url)
    out.raise_for_status()
    return out.json()


def _set_run_invoker_iam(client: httpx.Client) -> None:
    url = f"https://run.googleapis.com/v2/projects/{PROJECT_ID}/locations/{REGION}/services/{SERVICE_ID}:getIamPolicy"
    res = client.get(url)
    res.raise_for_status()
    policy = res.json()
    bindings = policy.get("bindings", [])
    iap_member = f"serviceAccount:{IAP_SA_EMAIL}"
    invoker_binding = next((b for b in bindings if b.get("role") == "roles/run.invoker"), None)
    if invoker_binding:
        if iap_member not in invoker_binding.get("members", []):
            invoker_binding.setdefault("members", []).append(iap_member)
    else:
        bindings.append({"role": "roles/run.invoker", "members": [iap_member]})
    policy["bindings"] = bindings
    set_res = client.post(
        f"https://run.googleapis.com/v2/projects/{PROJECT_ID}/locations/{REGION}/services/{SERVICE_ID}:setIamPolicy",
        json={"policy": policy},
    )
    set_res.raise_for_status()


def _is_oauth_setup_error(status_code: int, error_text: str) -> bool:
    if status_code not in (400, 403, 404):
        return False
    lowered = error_text.lower()
    keywords = ("oauth", "brand", "client", "support email", "consent screen", "user outside")
    return any(kw in lowered for kw in keywords)


def _set_iap_accessor_iam(client: httpx.Client) -> Dict[str, Any]:
    iap_resource = f"projects/{PROJECT_NUMBER}/iap_web/cloud_run-{REGION}/services/{SERVICE_ID}"
    url = f"https://iap.googleapis.com/v1/{iap_resource}:getIamPolicy"
    res = client.post(url, json={})
    console_url = f"https://console.cloud.google.com/security/iap?project={PROJECT_ID}"
    if res.status_code != 200:
        if _is_oauth_setup_error(res.status_code, res.text):
            return {"needs_console_oauth": True, "serviceConsoleURL": console_url, "error": res.text}
        res.raise_for_status()
    policy = res.json()
    bindings = policy.get("bindings", [])
    user_member = f"user:{OWNER_EMAIL}"
    role = "roles/iap.httpsResourceAccessor"
    accessor_binding = next((b for b in bindings if b.get("role") == role), None)
    if accessor_binding:
        if user_member not in accessor_binding.get("members", []):
            accessor_binding.setdefault("members", []).append(user_member)
    else:
        bindings.append({"role": role, "members": [user_member]})
    policy["bindings"] = bindings
    set_res = client.post(f"https://iap.googleapis.com/v1/{iap_resource}:setIamPolicy", json={"policy": policy})
    if set_res.status_code != 200:
        if _is_oauth_setup_error(set_res.status_code, set_res.text):
            return {"needs_console_oauth": True, "serviceConsoleURL": console_url, "error": set_res.text}
        set_res.raise_for_status()
    return {"needs_console_oauth": False, "serviceConsoleURL": console_url}


def deploy_gateway(client: httpx.Client) -> Dict[str, Any]:
    _ensure_service_account(client)
    _enable_service(client, "run.googleapis.com")
    _generate_service_identities(client)
    run_agent = f"serviceAccount:service-{PROJECT_NUMBER}@serverless-robot-prod.iam.gserviceaccount.com"
    _grant_project_iam(client, "roles/run.serviceAgent", run_agent)
    _ensure_ingress_firewall(client)
    svc = _deploy_cloud_run(client)
    _set_run_invoker_iam(client)
    iap_status = _set_iap_accessor_iam(client)
    return {
        "service": svc.get("name", SERVICE_ID),
        "uri": svc.get("uri", PUBLIC_ORIGIN),
        "public_origin": PUBLIC_ORIGIN,
        "iap_enabled": True,
        "iap_status": iap_status,
    }
