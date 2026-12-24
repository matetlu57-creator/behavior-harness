"""Unit tests for Cloud Run gateway specification, Nginx security map, and deployment flow."""

import httpx

from deploy.cloud_run_gateway import (
    PROJECT_ID,
    PROJECT_NUMBER,
    PUBLIC_ORIGIN,
    SERVICE_ID,
    build_nginx_conf,
    build_service_spec,
    deploy_gateway,
)


def test_build_service_spec_contract():
    spec = build_service_spec()
    assert spec["ingress"] == "INGRESS_TRAFFIC_ALL"
    assert spec["iapEnabled"] is True
    template = spec["template"]
    assert template["scaling"] == {"minInstanceCount": 0, "maxInstanceCount": 2}
    assert template["maxInstanceRequestConcurrency"] == 20
    assert template["timeout"] == "3600s"
    vpc = template["vpcAccess"]
    assert vpc["egress"] == "PRIVATE_RANGES_ONLY"
    assert vpc["networkInterfaces"][0]["tags"] == ["mouse-harness-gateway"]
    container = template["containers"][0]
    assert container["ports"] == [{"name": "h2c", "containerPort": 8080}]
    assert container["resources"] == {"limits": {"cpu": "1", "memory": "256Mi"}, "cpuIdle": True}
    cmd = container["args"][1]
    assert "nginx -g 'daemon off;'" in cmd
    assert "map $http_origin $origin_allowed" in cmd
    assert "\\$http_origin" not in cmd


def test_build_nginx_conf_origin_protection_and_streaming():
    conf = build_nginx_conf()
    assert "map_hash_bucket_size 128;" in conf
    assert "http2 on;" in conf
    assert "client_max_body_size 0;" in conf
    assert "proxy_buffering off;" in conf
    assert "proxy_request_buffering off;" in conf
    assert f'"{PUBLIC_ORIGIN}" 1;' in conf
    assert "map $request_method $is_mutation {" in conf
    assert "GET 0;" in conf
    assert "default 1;" in conf
    assert '"1:0" 1;' in conf
    assert "if ($block_request = 1) {" in conf
    assert "return 403;" in conf
    assert f'"1:{PUBLIC_ORIGIN}" "http://localhost:5173";' in conf
    assert "proxy_set_header Host localhost;" in conf
    assert "proxy_set_header Origin $normalized_origin;" in conf
    assert "proxy_pass http://10.128.0.2:8080;" in conf


def test_deploy_gateway_rest_flow(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    created_calls = []
    run_poll_count = 0
    service_usage_poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal run_poll_count, service_usage_poll_count
        url = str(request.url)
        created_calls.append((request.method, url))

        if "serviceAccounts" in url and request.method == "GET":
            return httpx.Response(200, json={"accounts": []})
        if "serviceAccounts" in url and request.method == "POST":
            return httpx.Response(
                200, json={"email": f"mouse-harness-gateway@{PROJECT_ID}.iam.gserviceaccount.com"}
            )
        if "services/run.googleapis.com:enable" in url:
            return httpx.Response(200, json={"name": "operations/enable-op-1", "done": False})
        if ":generateServiceIdentity" in url:
            return httpx.Response(200, json={"done": True})
        if "serviceusage.googleapis.com/v1/operations/enable-op-1" in url:
            service_usage_poll_count += 1
            return httpx.Response(200, json={"name": "operations/enable-op-1", "done": True})
        if ":getIamPolicy" in url and "locations" not in url and "iap_web" not in url:
            return httpx.Response(200, json={"bindings": [], "etag": "BwW1234="})
        if ":setIamPolicy" in url and "locations" not in url and "iap_web" not in url:
            return httpx.Response(200, json={"bindings": [], "etag": "BwW1234="})
        if "firewalls/allow-gateway-to-backend-8080" in url and request.method == "GET":
            return httpx.Response(404, json={"error": {"code": 404}})
        if "firewalls" in url and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "selfLink": f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}/global/operations/op-fw-1"
                },
            )
        if "operations/op-fw-1" in url:
            return httpx.Response(200, json={"status": "DONE"})
        if ":getIamPolicy" in url and f"locations/us-central1/services/{SERVICE_ID}:getIamPolicy" in url:
            return httpx.Response(200, json={"bindings": [], "etag": "etag1"})
        if ":setIamPolicy" in url and f"locations/us-central1/services/{SERVICE_ID}:setIamPolicy" in url:
            body = request.read().decode()
            assert "roles/run.invoker" in body
            assert f"serviceAccount:service-{PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" in body
            assert "allUsers" not in body
            assert "allAuthenticatedUsers" not in body
            return httpx.Response(200, json={"bindings": [], "etag": "etag1"})
        if f"locations/us-central1/services/{SERVICE_ID}" in url and request.method == "GET":
            return httpx.Response(200, json={"name": SERVICE_ID, "uri": PUBLIC_ORIGIN})
        if f"locations/us-central1/services/{SERVICE_ID}" in url and request.method == "PATCH":
            return httpx.Response(200, json={"name": "operations/srv-patch-1", "done": False})
        if "run.googleapis.com/v2/operations/srv-patch-1" in url:
            run_poll_count += 1
            return httpx.Response(200, json={"name": "operations/srv-patch-1", "done": True})
        if "iap_web" in url and ":getIamPolicy" in url:
            return httpx.Response(200, json={"bindings": [], "etag": "iap-etag"})
        if "iap_web" in url and ":setIamPolicy" in url:
            body = request.read().decode()
            assert "owner@example.invalid" in body
            assert "roles/iap.httpsResourceAccessor" in body
            return httpx.Response(200, json={"bindings": [], "etag": "iap-etag"})
        return httpx.Response(200, json={"done": True})

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)
    result = deploy_gateway(client)
    assert result["public_origin"] == PUBLIC_ORIGIN
    assert result["iap_enabled"] is True
    assert result["iap_status"]["needs_console_oauth"] is False
    assert run_poll_count == 1
    assert service_usage_poll_count == 1
