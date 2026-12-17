# Built-in imports
import ipaddress
import json
import re
import shlex
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

# External library imports
from loguru import logger

# Local application/library specific imports
from toboggan.core.action import BaseAction
from toboggan.core.utils.jwt import parse_jwt

JsonObject = dict[str, Any]
PermissionGroup = tuple[tuple[str, ...], list[str], tuple[str, ...], tuple[str, ...]]

# High-value permissions to probe when the rules review is incomplete.
_ACCESS_PROBES = [
    {"resource": "secrets", "verb": "list", "group": ""},
    {"resource": "secrets", "verb": "get", "group": ""},
    {"resource": "configmaps", "verb": "list", "group": ""},
    {"resource": "pods", "verb": "create", "group": ""},
    {"resource": "pods/exec", "verb": "create", "group": ""},
    {"resource": "serviceaccounts", "verb": "list", "group": ""},
    {"resource": "serviceaccounts/token", "verb": "create", "group": ""},
    {"resource": "roles", "verb": "list", "group": "rbac.authorization.k8s.io"},
    {"resource": "clusterroles", "verb": "list", "group": "rbac.authorization.k8s.io"},
    {"resource": "rolebindings", "verb": "list", "group": "rbac.authorization.k8s.io"},
    {"resource": "nodes", "verb": "list", "group": ""},
]


class KubeCheckAction(BaseAction):
    """Enumerate Kubernetes identity, permissions, and pod configuration."""

    DESCRIPTION = "Enumerate Kubernetes identity, permissions, and pod configuration."
    SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
    POD_PAGE_SIZE = 50
    MAX_POD_PAGES = 3

    def run(self, api_server: str | None = None) -> None:
        """Enumerate Kubernetes identity, permissions, and pod configuration.

        Args:
            api_server: Custom API server URL (e.g. https://host:443).
                        Discovered from environment when omitted.
        """
        logger.info("Kubernetes pod enumeration")
        self._cat = self._os_helper.get_command_location("cat")
        if not self._cat:
            logger.warning("No usable cat command found.")
            return
        token = self._read_file("token")
        if not token or token.startswith("cat:"):
            logger.warning("No Kubernetes service account token found.")
            return
        try:
            _, claims, _ = parse_jwt(token)
            if not isinstance(claims, dict):
                raise TypeError("JWT payload is not an object")
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning(f"Could not decode token claims: {exc}")
            claims = {}
        self._summarize_token(claims)

        namespace = self._namespace(claims)
        if not namespace or not self._prepare_api(api_server):
            return
        logger.info(f"Namespace: {namespace}; API: {self._api}")
        self._review_identity(claims.get("sub"))

        rules = self._request(
            "/apis/authorization.k8s.io/v1/selfsubjectrulesreviews",
            "Permission review",
            {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectRulesReview",
                "spec": {"namespace": namespace},
            },
            kind="SelfSubjectRulesReview",
        )
        incomplete = False
        if rules is not None:
            incomplete = self._summarize_rules(rules)

        if incomplete:
            self._probe_permissions(namespace)

        kube_claims = self._mapping(claims.get("kubernetes.io"))
        pod_claim = self._mapping(kube_claims.get("pod"))
        pod = self._find_pod(namespace, pod_claim.get("name"), pod_claim.get("uid"))
        if pod:
            self._summarize_pod(pod)
        else:
            logger.warning("Current Pod configuration unavailable; trying deployment.")
            self._try_deployment(namespace, claims)

    def _namespace(self, claims: JsonObject) -> str | None:
        kube_claims = self._mapping(claims.get("kubernetes.io"))
        claimed = kube_claims.get("namespace") or claims.get("kubernetes.io/serviceaccount/namespace")
        namespace = self._read_file("namespace")
        if self._valid_namespace(namespace):
            if claimed and claimed != namespace:
                logger.warning("Namespace file differs from the token claim.")
            return namespace
        if self._valid_namespace(claimed):
            logger.warning("Namespace file unavailable; using the token claim.")
            return claimed
        logger.warning("No valid namespace found; not assuming default.")
        return None

    def _prepare_api(self, api_server: str | None = None) -> bool:
        printf = self._os_helper.get_command_location("printf")
        curl = self._os_helper.get_command_location("curl")
        if not printf or not curl:
            logger.warning("Kubernetes API checks require printf and curl.")
            return False

        if api_server:
            # Validate the user-supplied URL.
            if not re.fullmatch(r"https://[A-Za-z0-9.\[\]:_-]+(?::\d+)?", api_server):
                logger.warning(f"Invalid API server URL: {api_server}")
                return False
            self._api = api_server.rstrip("/")
        else:
            try:
                environment = (
                    self._executor.remote_execute(
                        f'{printf} "%s\\n%s" "$KUBERNETES_SERVICE_HOST" '
                        '"${KUBERNETES_SERVICE_PORT_HTTPS:-${KUBERNETES_SERVICE_PORT:-443}}"',
                        retry=False,
                        raise_on_failure=True,
                        debug=False,
                    )
                    .strip()
                    .splitlines()
                )
            except Exception as exc:
                logger.warning(f"Cannot read Kubernetes API environment: {type(exc).__name__}.")
                return False
            self._api = self._api_server(*environment) if len(environment) == 2 else None
            if not self._api:
                logger.warning("Kubernetes API address unavailable or invalid.")
                return False

        self._curl = (
            f"{curl} -sS --connect-timeout 3 --max-time 10 "
            f"--cacert {shlex.quote(self.SERVICE_ACCOUNT_DIR + '/ca.crt')} "
            '-H "Authorization: Bearer '
            f'$({self._cat} {shlex.quote(self.SERVICE_ACCOUNT_DIR + "/token")})"'
        )
        return True

    @staticmethod
    def _mapping(value: Any) -> JsonObject:
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _text(value: Any) -> str:
        encoded = json.dumps(value, sort_keys=True)
        if isinstance(value, str) and value and value == value.strip():
            return encoded[1:-1]
        return encoded

    def _read_file(self, name: str) -> str:
        try:
            return self._executor.remote_execute(
                f"{self._cat} {shlex.quote(self.SERVICE_ACCOUNT_DIR + '/' + name)}",
                retry=False,
                raise_on_failure=True,
                debug=False,
            ).strip()
        except Exception as exc:
            logger.warning(f"Cannot read service account {name}: {type(exc).__name__}.")
            return ""

    @staticmethod
    def _valid_namespace(value: Any) -> bool:
        return isinstance(value, str) and bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value))

    @staticmethod
    def _api_server(host: str, port: str) -> str | None:
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            return None
        if ":" in host:
            try:
                host = f"[{ipaddress.IPv6Address(host.strip('[]'))}]"
            except ValueError:
                return None
        elif not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
            return None
        return f"https://{host}:{port}"

    def _request(self, path: str, label: str, payload: JsonObject | None = None, *, kind: str, quiet: bool = False) -> JsonObject | None:
        method = "POST" if payload is not None else "GET"
        url = self._api + path
        command = self._curl
        if payload is not None:
            command += f" -H 'Content-Type: application/json' -X POST -d {shlex.quote(json.dumps(payload))}"
        command += f" {shlex.quote(url)}"
        logger.debug(f"API command: {command}")
        try:
            raw = self._executor.remote_execute(
                command + " -w '\\n%{http_code}'",
                timeout=15,
                retry=False,
                raise_on_failure=True,
                debug=False,
            )
        except Exception as exc:
            if not quiet:
                logger.warning(f"{label}: request failed ({type(exc).__name__}).")
            return None
        body, separator, status = raw.rstrip("\r\n").rpartition("\n")
        if not separator or not re.fullmatch(r"\d{3}", status):
            if not quiet:
                logger.warning(f"{label}: HTTP status unavailable.")
            return None
        if status == "000":
            if not quiet:
                logger.warning(f"{label}: transport failure before an HTTP response.")
            return None
        try:
            response = json.loads(body)
        except ValueError:
            response = None
        if not 200 <= int(status) < 300:
            if not quiet:
                reason = self._mapping(response).get("reason")
                detail = f" ({self._text(reason)})" if reason else ""
                logger.warning(f"{label}: HTTP {status}{detail}.")
            return None
        if not isinstance(response, dict):
            if not quiet:
                logger.warning(f"{label}: expected a JSON object.")
            return None
        if response.get("kind") != kind:
            if not quiet:
                logger.warning(f"{label}: expected {kind}, got {self._text(response.get('kind'))}.")
            return None
        if not quiet:
            logger.success(f"{label}: {method} {url} - HTTP {status}.")
        return response

    def _summarize_token(self, claims: JsonObject) -> None:
        if not claims:
            return
        logger.info(f"Token subject (decoded, unverified): {self._text(claims.get('sub', 'unavailable'))}")
        details = [
            f"{label}: {self._text(claims[key])}"
            for key, label in (("iss", "issuer"), ("aud", "audience"))
            if key in claims
        ]
        if details:
            logger.info(f"Token claims: {'; '.join(details)}")
        expiry = claims.get("exp")
        if expiry is None:
            return
        try:
            if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
                raise TypeError("not a numeric timestamp")
            expires = datetime.fromtimestamp(expiry, UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            logger.warning("Token expiry is invalid.")
            return
        if expires <= datetime.now(UTC):
            logger.warning(f"Token expired at {expires:%Y-%m-%d %H:%M:%S} UTC.")
        else:
            logger.info(f"Token expires at {expires:%Y-%m-%d %H:%M:%S} UTC.")

    def _review_identity(self, subject: Any) -> None:
        response = self._request(
            "/apis/authentication.k8s.io/v1/selfsubjectreviews",
            "Identity review",
            {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"},
            kind="SelfSubjectReview",
        )
        if response is None:
            return
        status = self._mapping(response.get("status"))
        user = self._mapping(status.get("userInfo"))
        if not user.get("username"):
            logger.warning("Identity review returned no username; API identity unconfirmed.")
            return
        logger.info(f"API identity: {self._text(user['username'])}")
        if subject and subject != user["username"]:
            logger.warning("API identity differs from the token subject.")

    @staticmethod
    def _group_rules(rules: list[JsonObject]) -> list[PermissionGroup]:
        grants = {}
        for rule in rules:
            groups = tuple(sorted(set(rule.get("apiGroups", []))))
            names = tuple(sorted(set(rule.get("resourceNames", []))))
            for resource in rule.get("resources", []):
                grants.setdefault((groups, resource, names), set()).update(rule.get("verbs", []))
        grouped = {}
        for (groups, resource, names), verbs in sorted(grants.items()):
            grouped.setdefault((groups, tuple(sorted(verbs)), names), []).append(resource)
        return [(groups, resources, verbs, names) for (groups, verbs, names), resources in grouped.items()]

    @staticmethod
    def _batches(items: Iterable[str]) -> Iterator[str]:
        batch = []
        for item in items:
            if batch and len(", ".join([*batch, item])) > 100:
                yield ", ".join(batch)
                batch = []
            batch.append(item)
        if batch:
            yield ", ".join(batch)

    def _summarize_rules(self, review: JsonObject) -> bool:
        """Log the rules review. Returns True if the review is incomplete."""
        status = self._mapping(review.get("status"))
        incomplete = status.get("incomplete") is not False
        if incomplete:
            logger.warning("Permission review is incomplete or completeness is unknown.")
        if status.get("evaluationError"):
            logger.warning(f"Permission review error: {self._text(status['evaluationError'])}")
        grouped = self._group_rules(status.get("resourceRules", []))
        if not grouped:
            logger.info("No resource permissions reported.")
        for groups, resources, verbs, names in grouped:
            label = ", ".join(group or "core" for group in groups) or "unknown group"
            restriction = f"; names: {', '.join(names)}" if names else ""
            for batch in self._batches(resources):
                logger.info(f"Permission [{label}]: {batch} - {', '.join(verbs)}{restriction}")
        for rule in status.get("nonResourceRules", []):
            verbs = ", ".join(rule.get("verbs", []))
            for batch in self._batches(rule.get("nonResourceURLs", [])):
                logger.info(f"Permission [non-resource URLs]: {batch} - {verbs}")
        return incomplete

    def _probe_permissions(self, namespace: str) -> None:
        """Probe high-value permissions individually via SelfSubjectAccessReview."""
        logger.info("Probing additional permissions (rules review was incomplete).")
        allowed = []
        denied = []
        for probe in _ACCESS_PROBES:
            result = self._request(
                "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                f"Probe {probe['verb']} {probe['resource']}",
                {
                    "apiVersion": "authorization.k8s.io/v1",
                    "kind": "SelfSubjectAccessReview",
                    "spec": {
                        "resourceAttributes": {
                            "namespace": namespace,
                            "verb": probe["verb"],
                            "resource": probe["resource"],
                            "group": probe["group"],
                        }
                    },
                },
                kind="SelfSubjectAccessReview",
                quiet=True,
            )
            tag = f"{probe['verb']} {probe['resource']}"
            if result and self._mapping(result.get("status")).get("allowed"):
                allowed.append(tag)
            else:
                denied.append(tag)
        if allowed:
            for perm in allowed:
                logger.warning(f"Probe ALLOWED: {perm}")
        else:
            logger.info("No additional permissions discovered via probing.")

    def _find_pod(self, namespace: str, name: Any, uid: Any) -> JsonObject | None:
        path = f"/api/v1/namespaces/{quote(namespace, safe='')}/pods"
        if isinstance(name, str) and name:
            pod = self._request(f"{path}/{quote(name, safe='')}", "Current Pod", kind="Pod")
            if pod is not None:
                metadata = pod.get("metadata", {})
                if metadata.get("name") == name and (not uid or metadata.get("uid") == uid):
                    return pod
                logger.warning("Pod name/UID does not match token claim.")
                return None
        continuation = ""
        for _ in range(self.MAX_POD_PAGES):
            query = {"limit": self.POD_PAGE_SIZE}
            if isinstance(name, str) and name:
                query["fieldSelector"] = f"metadata.name={name}"
            if continuation:
                query["continue"] = continuation
            page = self._request(f"{path}?{urlencode(query)}", "Namespace pod list", kind="PodList")
            if page is None:
                return None
            current = None
            for pod in page.get("items", []):
                metadata = pod.get("metadata", {})
                matches = (
                    (name or uid)
                    and (not name or metadata.get("name") == name)
                    and (not uid or metadata.get("uid") == uid)
                )
                if matches:
                    current = pod
                else:
                    logger.info(
                        f"Pod: {self._text(metadata.get('name'))} "
                        f"({self._text(pod.get('status', {}).get('phase', 'unknown'))})"
                    )
            if current:
                return current
            continuation = page.get("metadata", {}).get("continue", "")
            if not continuation:
                return None
        logger.warning("Pod listing reached the page limit; results are partial.")
        return None

    def _try_deployment(self, namespace: str, claims: JsonObject) -> None:
        """Fall back to the deployment spec when pod read is forbidden."""
        kube_claims = self._mapping(claims.get("kubernetes.io"))
        sa_name = kube_claims.get("serviceaccount", {}).get("name") if isinstance(kube_claims.get("serviceaccount"), dict) else None
        # Try KUBERNETES_DEPLOYMENT_NAME env var via the token's pod reference,
        # or fall back to the service account name (often matches the deployment).
        candidates = []
        pod_ref = self._mapping(kube_claims.get("pod"))
        pod_name = pod_ref.get("name", "")
        if isinstance(pod_name, str) and pod_name:
            # Strip replicaset suffix: "deploy-name-hash-hash" -> "deploy-name"
            parts = pod_name.rsplit("-", 2)
            if len(parts) >= 3:
                candidates.append(parts[0])
        if sa_name and sa_name not in candidates:
            candidates.append(sa_name)

        path = f"/apis/apps/v1/namespaces/{quote(namespace, safe='')}/deployments"
        for name in candidates:
            deploy = self._request(f"{path}/{quote(name, safe='')}", f"Deployment {name}", kind="Deployment")
            if deploy is not None:
                self._summarize_deployment(deploy)
                return
        if not candidates:
            logger.warning("No deployment name candidates to try.")

    def _summarize_deployment(self, deploy: JsonObject) -> None:
        metadata = deploy.get("metadata", {})
        spec = deploy.get("spec", {})
        template = self._mapping(spec.get("template"))
        pod_spec = self._mapping(template.get("spec"))
        logger.info(f"Deployment: {self._text(metadata.get('name'))} (replicas: {spec.get('replicas', '?')})")
        self._summarize_spec(pod_spec, is_template=True)

        secret_refs = self._extract_secret_refs(pod_spec)
        if secret_refs:
            logger.info(f"Referenced secrets: {', '.join(sorted(secret_refs))}")
            self._try_read_secrets(metadata.get("namespace", ""), secret_refs)

    @staticmethod
    def _extract_secret_refs(pod_spec: JsonObject) -> set[str]:
        refs = set()
        for kind in ("initContainers", "containers"):
            for container in pod_spec.get(kind, []):
                for env in container.get("env", []):
                    value_from = env.get("valueFrom")
                    if isinstance(value_from, dict):
                        secret_ref = value_from.get("secretKeyRef")
                        if isinstance(secret_ref, dict) and secret_ref.get("name"):
                            refs.add(secret_ref["name"])
        return refs

    def _try_read_secrets(self, namespace: str, secret_names: set[str]) -> None:
        if not namespace:
            return
        path = f"/api/v1/namespaces/{quote(namespace, safe='')}/secrets"
        readable = []
        denied = []
        for name in sorted(secret_names):
            secret = self._request(f"{path}/{quote(name, safe='')}", f"Secret {name}", kind="Secret", quiet=True)
            if secret is not None:
                readable.append(name)
                data = secret.get("data", {})
                for key in sorted(data):
                    logger.warning(f"Secret {name}/{key}: <base64 value present>")
            else:
                denied.append(name)
        if denied:
            logger.info(f"Secrets denied (403): {', '.join(denied)}")

    def _summarize_pod(self, pod: JsonObject) -> None:
        metadata, spec, status = (
            pod.get("metadata", {}),
            pod.get("spec", {}),
            pod.get("status", {}),
        )
        logger.info(f"Pod: {self._text(metadata.get('name'))} ({self._text(status.get('phase', 'unknown'))})")
        context = [f"service account {self._text(spec.get('serviceAccountName', 'default'))}"]
        context.extend(
            f"owner {self._text(owner.get('kind'))}/{self._text(owner.get('name'))}"
            for owner in metadata.get("ownerReferences", [])
        )
        scc = self._mapping(metadata.get("annotations")).get("openshift.io/scc")
        if scc:
            context.append(f"SCC {self._text(scc)}")
        logger.info("; ".join(context))
        logger.info(
            f"Node: {self._text(spec.get('nodeName', 'unknown'))} "
            f"({self._text(status.get('hostIP', 'unknown'))}); "
            f"pod IP: {self._text(status.get('podIP', 'unknown'))}"
        )
        shared = [key for key in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace") if spec.get(key)]
        if shared:
            logger.warning(f"Shared namespaces: {', '.join(shared)}")

        runtime_map = {}
        for _, status_key, _ in (
            ("containers", "containerStatuses", "Container"),
            ("initContainers", "initContainerStatuses", "Init container"),
            ("ephemeralContainers", "ephemeralContainerStatuses", "Ephemeral container"),
        ):
            for item in status.get(status_key, []):
                runtime_map[item.get("name")] = item

        self._summarize_spec(spec, is_template=False, runtime_map=runtime_map)

        secret_refs = self._extract_secret_refs(spec)
        if secret_refs:
            logger.info(f"Referenced secrets: {', '.join(sorted(secret_refs))}")
            self._try_read_secrets(metadata.get("namespace", ""), secret_refs)

    def _summarize_spec(
        self,
        pod_spec: JsonObject,
        is_template: bool = False,
        runtime_map: dict[str, JsonObject] | None = None,
    ) -> None:
        """Summarize containers, then deduplicated mounts and secrets."""
        if runtime_map is None:
            runtime_map = {}

        volumes = {item.get("name"): item for item in pod_spec.get("volumes", [])}
        pod_security = self._mapping(pod_spec.get("securityContext"))

        all_secret_envs: list[str] = []
        all_mounts: dict[str, str] = {}  # mountPath -> "source (access)" deduplicated
        mount_warnings: dict[str, str] = {}

        container_kinds = [("initContainers", "init"), ("containers", "container")]
        if not is_template:
            container_kinds.append(("ephemeralContainers", "ephemeral"))

        for kind_key, kind_label in container_kinds:
            for container in pod_spec.get(kind_key, []):
                name = container.get("name", "unknown")
                runtime = runtime_map.get(name, {})
                security = self._mapping(container.get("securityContext"))
                run_as_user = security.get("runAsUser", pod_security.get("runAsUser"))
                image = container.get("image", "unknown")
                # Shorten image: keep only the last path segment + tag
                short_image = image.rsplit("/", 1)[-1] if "/" in image else image

                state = self._mapping(runtime.get("state"))
                phase = next(iter(state), "template" if is_template else "state unavailable")

                # Build compact one-liner
                parts = [f"{kind_label} {name}: {short_image} ({phase})"]
                if run_as_user is not None:
                    parts.append(f"uid={run_as_user}")

                # Risks inline
                risks = []
                if security.get("privileged"):
                    risks.append("privileged")
                if run_as_user == 0:
                    risks.append("root")
                if security.get("allowPrivilegeEscalation") is not False:
                    risks.append("privesc")
                if security.get("procMount") == "Unmasked":
                    risks.append("unmasked /proc")
                added = self._mapping(security.get("capabilities")).get("add")
                if added:
                    risks.append(f"+caps {self._text(added)}")

                # Secret env count
                secret_envs = []
                for env in container.get("env", []):
                    value_from = env.get("valueFrom")
                    if isinstance(value_from, dict) and value_from.get("secretKeyRef"):
                        ref = value_from["secretKeyRef"]
                        secret_envs.append(f"{env.get('name', '?')} <- {ref.get('name', '?')}/{ref.get('key', '?')}")
                if secret_envs:
                    parts.append(f"{len(secret_envs)} secret env(s)")
                    all_secret_envs.extend(secret_envs)

                mount_count = len(container.get("volumeMounts", []))
                if mount_count:
                    parts.append(f"{mount_count} mount(s)")

                log = logger.warning if risks else logger.info
                line = " | ".join(parts)
                if risks:
                    line += f" | RISKS: {', '.join(risks)}"
                log(line)

                # Collect mounts (deduplicated across containers)
                for mount in container.get("volumeMounts", []):
                    mount_path = mount.get("mountPath", "?")
                    if mount_path in all_mounts or mount_path in mount_warnings:
                        continue
                    vol = volumes.get(mount.get("name"), {})
                    vol_kind = next((key for key in vol if key != "name"), "unknown")
                    config = self._mapping(vol.get(vol_kind))
                    read_only = (
                        mount.get("readOnly") is True
                        or config.get("readOnly") is True
                        or vol_kind in ("secret", "configMap", "projected", "downwardAPI")
                    )
                    access = "ro" if read_only else "rw"
                    propagation = mount.get("mountPropagation")
                    if propagation:
                        access += f" {propagation}"
                    source = self._volume_source(vol_kind, config)
                    entry = f"{mount_path} -> {source} ({access})"
                    if vol_kind == "hostPath" or propagation == "Bidirectional":
                        mount_warnings[mount_path] = entry
                    else:
                        all_mounts[mount_path] = entry

        # Print grouped sections
        if all_secret_envs:
            logger.warning(f"Secret env vars ({len(all_secret_envs)}):")
            for s in all_secret_envs:
                logger.warning(f"  {s}")

        if mount_warnings:
            for entry in mount_warnings.values():
                logger.warning(f"Mount: {entry}")
        if all_mounts:
            logger.info(f"Mounts ({len(all_mounts)}):")
            for entry in all_mounts.values():
                logger.info(f"  {entry}")

    def _volume_source(self, kind: str, config: JsonObject) -> str:
        references = {
            "secret": ("Secret", "secretName"),
            "configMap": ("ConfigMap", "name"),
            "persistentVolumeClaim": ("PVC", "claimName"),
            "hostPath": ("host path", "path"),
            "csi": ("CSI driver", "driver"),
        }
        if kind in references:
            label, key = references[kind]
            return f"{label} {self._text(config.get(key, 'unknown'))}"
        if kind == "projected":
            sources = []
            for source in config.get("sources", []):
                if "serviceAccountToken" in source:
                    sources.append("service account token")
                elif "secret" in source or "configMap" in source:
                    key = "secret" if "secret" in source else "configMap"
                    sources.append(f"{key} {self._text(source[key].get('name'))}")
                elif "downwardAPI" in source:
                    sources.append("pod metadata")
                else:
                    sources.append(self._text(source))
            return "projected: " + ", ".join(sources)
        return kind
