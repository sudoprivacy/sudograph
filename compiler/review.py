"""Read-only review transport for registered canonical authoring stores.

The host supplies registration and the existing Gateway authority. A workspace
grant covers its registered scope. Export-only aliases select a fixed revision
and definition view without granting access to the workspace or record reader.
"""

from .gateway import Denied
from .model_contract import Refused
from .publication import Publication
from .source_payload import has_source_rows
from .workspace import Workspace

OPERATIONS = ["head", "graph", "context", "page", "export"]
CONTRACT = {
    "format": "sudograph-review/v1",
    "operations": OPERATIONS,
    "source_access": "complete registered resource scope; host-authorized on every operation",
    "model_writes": False,
}


class ReviewGateway:
    def __init__(self, workspaces, authority, *, publications=None):
        if authority is None:
            raise ValueError("ReviewGateway requires an authority")
        if any(not isinstance(store, Workspace) for store in workspaces.values()):
            raise ValueError("review resources must be operator-registered workspaces")
        self.workspaces, self.authority = dict(workspaces), authority

        self.publications = {}
        for alias, config in (publications or {}).items():
            publication = Publication(**config)
            if (
                not isinstance(alias, str) or not alias or alias in self.workspaces
                or publication.workspace not in self.workspaces
            ):
                raise ValueError("publication needs a distinct resource and a known workspace")
            self.publications[alias] = publication

    def _authorize(self, credential, resource, action="read"):
        self.authority.require(credential, resource, action)
        if resource not in self.workspaces:
            raise Denied("resource or operation unavailable")
        return self.workspaces[resource]

    def discover(self, credential):
        available = []
        for resource in self.workspaces:
            try:
                self._authorize(credential, resource)
            except Denied:
                continue
            available.append(resource)
        aliases = []
        for alias in self.publications:
            try:
                subject = self.authority.require(credential, alias, "export")
                if not isinstance(subject, str) or not subject.strip():
                    continue
            except Denied:
                continue
            aliases.append(alias)
        contract = {**CONTRACT, "views": available}
        if aliases:
            contract.update({
                "operations": [*OPERATIONS, "publication"], "publications": aliases,
                "publication": {
                    "params": {}, "result": ["html", "sheet", "receipt"],
                    "scope": "operator-pinned business view, no source rows or document payloads",
                },
            })
        return contract

    def html(self, credential, resource, *, endpoint="/v1"):
        return self.document(credential, resource, endpoint=endpoint)["html"]

    def document(self, credential, resource, *, endpoint="/v1"):
        """The host records exactly the revision served to its comment frame."""
        store = self._authorize(credential, resource)
        head = store.head()
        self._check_embedded_export(credential, resource, store, head["revision"])
        return {**head, "html": store.review(
            {"endpoint": endpoint, "resource": resource}, revision=head["revision"])}

    def _check_embedded_export(self, credential, resource, store, revision):
        model = store.read(revision=revision, product="model")
        if has_source_rows(model):
            # Frozen record bytes must not become an implicit bulk export via
            # a graph or HTML read. Normal live review contains neither payload.
            self.authority.require(credential, resource, "export")
        return model

    def execute(self, credential, resource, operation, **params):
        # Authorize before any store lookup, including unsupported operations.
        if operation in {"export", "publication"}:
            return self._export(credential, resource, operation, params)
        store = self._authorize(credential, resource)
        if operation not in OPERATIONS:
            raise Refused("READ_CONTRACT", "Unsupported review operation", "Read the contract")
        if operation == "page":
            if not {"revision", "context_digest", "id"} <= params.keys() or params.keys() - {
                "revision", "context_digest", "id", "offset", "limit"
            }:
                raise Refused(
                    "READ_CONTRACT", "Expected a version-bound source object page",
                    "Use revision, context_digest and an object id from the graph",
                )
            result = store.context_read({**params, "records": True})
            return {**result, "revision": params["revision"],
                    "context_digest": params["context_digest"]}
        if params:
            raise Refused(
                "READ_CONTRACT", "This operation takes no parameters", "Read the contract"
            )
        if operation == "head":
            return store.head()
        # Pin before reading: a concurrent edit cannot mix graph and context.
        head = store.head()
        if operation == "graph":
            return self._check_embedded_export(credential, resource, store, head["revision"])
        return store.read(revision=head["revision"], product="context")

    def _export(self, credential, resource, operation, params):
        subject = self.authority.require(credential, resource, "export")
        if not isinstance(subject, str) or not subject.strip():
            raise Denied("resource or operation unavailable")
        publication = self.publications.get(resource)
        if publication is None and (operation != "export" or resource not in self.workspaces):
            raise Denied("resource or operation unavailable")
        if params:
            raise Refused("READ_CONTRACT", "Export scope is host-owned", "Use the registered alias")
        try:
            if publication is not None:
                pair = publication.render(self.workspaces[publication.workspace])
                result = pair if operation == "publication" else pair["html"]
            else:
                store = self.workspaces[resource]
                result = store.checked_products(**store.head())["html"]
        except (KeyError, TypeError, ValueError) as error:
            # Only these fixed messages have no user or source data of their own.
            if isinstance(error, Refused) and error.code in {
                "SOURCE_REQUIRED", "CALCULATION_SCOPE", "BASIS_REQUIRED",
                "PUBLICATION_HISTORY", "CALCULATION_VALUE",
            }:
                raise
            # The source compiler can name private fields in its diagnostics.
            raise Refused(
                "PUBLICATION_INVALID", "Cannot verify publication",
                "Ask the owner to check the registered source and view", 409,
            ) from error
        if self.authority.require(credential, resource, "export") != subject:
            raise Denied("resource or operation unavailable")
        return result
