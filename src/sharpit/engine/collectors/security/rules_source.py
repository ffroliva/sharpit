"""Source rules over the app's own package (``engine/appsource.py``): password hashing and literal secrets."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator

from sharpit.engine.collectors.security import (
    Inputs,
    SecurityRule,
    Violation,
    is_plain,
    rule,
    source_file,
    source_modules,
    source_violation,
)
from sharpit.engine.masking import is_secret_value, is_sensitive_key

_PASSLIB = "https://passlib.readthedocs.io/en/stable/narr/context-tutorial.html"


_PLAINTEXT = frozenset({"plaintext", "ldap_plaintext"})
_LEGACY = frozenset(
    {
        "md5_crypt", "apr_md5_crypt", "sun_md5_crypt", "des_crypt", "bsdi_crypt", "bigcrypt", "crypt16",
        "hex_md5", "hex_sha1", "hex_sha256", "hex_sha512", "ldap_md5", "ldap_sha1", "ldap_salted_md5",
        "ldap_salted_sha1", "ldap_hex_md5", "ldap_hex_sha1", "mysql323", "mysql41", "postgres_md5", "oracle10",
        "nthash", "lmhash", "msdcc", "msdcc2", "cisco_pix", "cisco_asa", "cisco_type7", "unix_disabled",
    }
)  # fmt: skip
_MIN_BCRYPT_ROUNDS = 10
_MIN_NAMED_SECRET = 8


def _called(node: ast.Call, name: str) -> bool:
    func = node.func
    return (isinstance(func, ast.Name) and func.id == name) or (isinstance(func, ast.Attribute) and func.attr == name)


def _keyword(node: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in node.keywords if k.arg == name), None)


def _strings(node: ast.expr | None) -> list[str]:
    if not isinstance(node, ast.List | ast.Tuple):
        return []
    return [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]


def _int(node: ast.expr | None) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _calls(inputs: Inputs) -> Iterator[tuple[str, ast.Call]]:
    for module in source_modules(inputs):
        where = source_file(module)
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Call):
                yield where, node


def _contexts(test: Callable[[ast.Call], bool], message: str) -> Callable[[Inputs], list[Violation]]:
    def check(inputs: Inputs) -> list[Violation]:
        found = [(where, node) for where, node in _calls(inputs) if _called(node, "CryptContext") and test(node)]
        return [source_violation(where, node.lineno, message) for where, node in found]

    return check


def _default_scheme(node: ast.Call) -> str | None:
    default = _keyword(node, "default")
    if isinstance(default, ast.Constant) and isinstance(default.value, str):
        return default.value
    schemes = _strings(_keyword(node, "schemes"))
    return schemes[0] if schemes else None


def _first_int(*nodes: ast.expr | None) -> int | None:
    """The first integer literal; ``0`` counts (an ``or`` chain would skip it)."""
    return next((value for value in map(_int, nodes) if value is not None), None)


def _cheap_bcrypt(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for where, node in _calls(inputs):
        if _called(node, "CryptContext"):
            rounds = _first_int(_keyword(node, "bcrypt__rounds"), _keyword(node, "bcrypt__default_rounds"))
        elif _called(node, "gensalt"):
            rounds = _first_int(_keyword(node, "rounds"), node.args[0] if node.args else None)
        else:
            continue
        if rounds is not None and rounds < _MIN_BCRYPT_ROUNDS:
            message = f"bcrypt runs with fewer than {_MIN_BCRYPT_ROUNDS} rounds."
            found.append(source_violation(where, node.lineno, message))
    return found


def _target_names(node: ast.AST) -> list[str]:
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    names = [t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else "" for t in targets]
    return [n for n in names if n]


def _field_default(value: ast.expr | None) -> ast.expr | None:
    """``Field(default=...)`` / ``Field(...)``'s default; any other value as is."""
    if isinstance(value, ast.Call) and _called(value, "Field"):
        return _keyword(value, "default") or (value.args[0] if value.args else None)
    return value


def _named_values(node: ast.AST) -> Iterator[tuple[str, ast.expr | None]]:
    """(name, value) bindings: assignments, keyword arguments, string dict keys and parameter defaults."""
    if isinstance(node, ast.Assign | ast.AnnAssign):
        yield from ((name, _field_default(node.value)) for name in _target_names(node))
    elif isinstance(node, ast.keyword) and node.arg is not None:
        yield node.arg, node.value
    elif isinstance(node, ast.Dict):
        yield from (
            (key.value, value)
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        )
    elif isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        yield from zip((a.arg for a in positional[len(positional) - len(node.defaults) :]), node.defaults, strict=True)
        yield from zip((a.arg for a in node.kwonlyargs), node.kw_defaults, strict=True)


def _node_secrets(node: ast.AST, where: str) -> Iterator[Violation]:
    for name, value in _named_values(node):
        if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
            continue
        if len(value.value) >= _MIN_NAMED_SECRET and is_sensitive_key(name):
            shown = f"the secret-like name {name}" if is_plain(name) else "a secret-like name"
            message = f"assigns a literal to {shown}."
            yield source_violation(where, value.lineno, message)
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and is_secret_value(node.value):
        yield source_violation(where, node.lineno, "holds a literal the secret detectors flag.")


def _literal_secrets(inputs: Inputs) -> list[Violation]:
    found: dict[str, Violation] = {}  # one finding per location
    for module in source_modules(inputs):
        where = source_file(module)
        for node in ast.walk(module.tree):
            for violation in _node_secrets(node, where):
                found.setdefault(violation.target, violation)
    return sorted(found.values(), key=lambda v: (v.target.rpartition(":")[0], int(v.target.rpartition(":")[2])))


def _jwt_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names bound to the ``jwt`` module and to ``jwt.decode`` by top-level imports."""
    module_aliases = {"jwt"}
    decode_aliases: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            module_aliases.update(
                alias.asname or alias.name.split(".")[0] for alias in statement.names if alias.name == "jwt"
            )
        elif isinstance(statement, ast.ImportFrom) and statement.module == "jwt" and statement.level == 0:
            decode_aliases.update(alias.asname or alias.name for alias in statement.names if alias.name == "decode")
    return module_aliases, decode_aliases


def _is_jwt_decode(func: ast.expr, module_aliases: set[str], decode_aliases: set[str]) -> bool:
    if isinstance(func, ast.Name):
        return func.id in decode_aliases
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "decode"
        and isinstance(func.value, ast.Name)
        and func.value.id in module_aliases
    )


def _option_disabled(options: ast.expr | None, name: str) -> bool | None:
    """Whether the last setting of ``name`` is False; None when a literal does not set it. Unknown reads as False."""
    if not isinstance(options, ast.Dict):
        return False
    for key, value in reversed(list(zip(options.keys, options.values, strict=True))):
        if key is None:
            unpacked = _option_disabled(value, name)
            if unpacked is not None:
                return unpacked
        elif isinstance(key, ast.Constant) and key.value == name:
            return isinstance(value, ast.Constant) and value.value is False
    return None


def _passes_audience(call: ast.Call) -> bool:
    """An explicit non-None ``audience=``, or ``**kwargs`` that may carry one."""
    audience = _keyword(call, "audience")
    if audience is not None and not (isinstance(audience, ast.Constant) and audience.value is None):
        return True
    return any(keyword.arg is None for keyword in call.keywords)


def _audience_message(call: ast.Call) -> str | None:
    options = _keyword(call, "options")
    if _option_disabled(options, "verify_signature"):  # PyJWT then skips the audience check by default as well
        return "jwt.decode disables signature verification with verify_signature=False."
    if _option_disabled(options, "verify_aud"):
        return "jwt.decode disables audience validation with verify_aud=False."
    if not _passes_audience(call):
        return "Without audience=, PyJWT rejects tokens with aud, so the risk is tokens without an aud claim."
    return None


def _jwt_audience(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for module in source_modules(inputs):
        where = source_file(module)
        module_aliases, decode_aliases = _jwt_aliases(module.tree)
        for node in ast.walk(module.tree):
            if not (isinstance(node, ast.Call) and _is_jwt_decode(node.func, module_aliases, decode_aliases)):
                continue
            message = _audience_message(node)
            if message is not None:
                found.append(source_violation(where, node.lineno, message))
    return found


def _import_names(tree: ast.Module, module: str) -> tuple[set[str], dict[str, str]]:
    modules: set[str] = set()
    members: dict[str, str] = {}
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            modules.update(
                alias.asname or alias.name.split(".")[0]
                for alias in statement.names
                if alias.name == module or (alias.asname is None and alias.name.startswith(f"{module}."))
            )
        elif isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module == module:
            members.update((alias.asname or alias.name, alias.name) for alias in statement.names)
    return modules, members


_HTTP_REQUESTS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "request"})


def _called_imported(func: ast.expr, modules: set[str], members: dict[str, str], names: frozenset[str]) -> bool:
    if isinstance(func, ast.Name):
        return members.get(func.id) in names
    return (
        isinstance(func, ast.Attribute)
        and func.attr in names
        and isinstance(func.value, ast.Name)
        and func.value.id in modules
    )


def _tls_verification(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for module in source_modules(inputs):
        where = source_file(module)
        requests_modules, requests_members = _import_names(module.tree, "requests")
        httpx_modules, httpx_members = _import_names(module.tree, "httpx")
        ssl_modules, ssl_members = _import_names(module.tree, "ssl")
        tls_calls = _HTTP_REQUESTS | {"Client", "AsyncClient", "Session"}
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call):
                continue
            request_call = _called_imported(
                node.func, requests_modules, requests_members, tls_calls
            ) or _called_imported(node.func, httpx_modules, httpx_members, tls_calls)
            ssl_call = _called_imported(node.func, ssl_modules, ssl_members, frozenset({"_create_unverified_context"}))
            verify = _keyword(node, "verify")
            if (request_call and isinstance(verify, ast.Constant) and verify.value is False) or ssl_call:
                found.append(source_violation(where, node.lineno, "TLS certificate validation is disabled."))
    return found


def _ssl_context_names(tree: ast.Module, modules: set[str], members: dict[str, str]) -> set[str]:
    names: set[str] = set()
    constructors = frozenset({"SSLContext", "create_default_context"})
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign | ast.AnnAssign)
            and isinstance(node.value, ast.Call)
            and _called_imported(node.value.func, modules, members, constructors)
        ):
            names.update(_target_names(node))
    return names


def _assigned_targets(node: ast.Assign | ast.AnnAssign) -> list[ast.expr]:
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _disables_hostname(node: ast.AST, contexts: set[str]) -> bool:
    if not isinstance(node, ast.Assign | ast.AnnAssign):
        return False
    if not isinstance(node.value, ast.Constant) or node.value.value is not False:
        return False
    return any(
        isinstance(target, ast.Attribute)
        and target.attr == "check_hostname"
        and isinstance(target.value, ast.Name)
        and target.value.id in contexts
        for target in _assigned_targets(node)
    )


def _sets_cert_none(node: ast.AST, contexts: set[str], ssl_modules: set[str], cert_none_names: set[str]) -> bool:
    if not isinstance(node, ast.Assign | ast.AnnAssign):
        return False
    value = node.value
    is_cert_none = (
        isinstance(value, ast.Attribute)
        and value.attr == "CERT_NONE"
        and isinstance(value.value, ast.Name)
        and value.value.id in ssl_modules
    ) or (isinstance(value, ast.Name) and value.id in cert_none_names)
    return is_cert_none and any(
        isinstance(target, ast.Attribute)
        and target.attr == "verify_mode"
        and isinstance(target.value, ast.Name)
        and target.value.id in contexts
        for target in _assigned_targets(node)
    )


def _tls_hostname_verification(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for module in source_modules(inputs):
        where = source_file(module)
        ssl_modules, ssl_members = _import_names(module.tree, "ssl")
        context_names = _ssl_context_names(module.tree, ssl_modules, ssl_members)
        cert_none_names = {alias for alias, imported in ssl_members.items() if imported == "CERT_NONE"}
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Assign | ast.AnnAssign):
                continue
            if _disables_hostname(node, context_names):
                found.append(source_violation(where, node.lineno, "TLS hostname verification is disabled."))
            if _sets_cert_none(node, context_names, ssl_modules, cert_none_names):
                found.append(source_violation(where, node.lineno, "TLS certificate validation is disabled."))
    return found


_DESERIALIZERS = {"pickle": frozenset({"load", "loads"}), "dill": frozenset({"load", "loads"})}


def _deserialization_call(node: ast.Call, aliases: dict[str, tuple[set[str], dict[str, str]]]) -> bool:
    if any(_called_imported(node.func, *aliases[name], names) for name, names in _DESERIALIZERS.items()):
        return True
    return _called_imported(node.func, *aliases["jsonpickle"], frozenset({"decode", "loads"}))


def _yaml_call_name(func: ast.expr, modules: set[str], members: dict[str, str]) -> str | None:
    if isinstance(func, ast.Name):
        return members.get(func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in modules:
        return func.attr
    return None


def _unsafe_yaml_call(node: ast.Call, modules: set[str], members: dict[str, str]) -> bool:
    call_name = _yaml_call_name(node.func, modules, members)
    if call_name == "full_load":
        return True
    if call_name != "load" or any(keyword.arg is None for keyword in node.keywords):
        return False
    loader = _keyword(node, "Loader")
    if loader is None:
        return len(node.args) <= 1
    if isinstance(loader, ast.Name):
        return members.get(loader.id) not in {"SafeLoader", "CSafeLoader", None} and members.get(loader.id) in {
            "Loader",
            "UnsafeLoader",
            "CLoader",
        }
    return (
        isinstance(loader, ast.Attribute)
        and isinstance(loader.value, ast.Name)
        and loader.value.id in modules
        and loader.attr in {"Loader", "UnsafeLoader", "CLoader"}
    )


def _unsafe_deserialization(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for module in source_modules(inputs):
        where = source_file(module)
        aliases = {name: _import_names(module.tree, name) for name in (*_DESERIALIZERS, "jsonpickle", "yaml")}
        yaml_modules, yaml_members = aliases["yaml"]
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call):
                continue
            if _deserialization_call(node, aliases) or _unsafe_yaml_call(node, yaml_modules, yaml_members):
                found.append(source_violation(where, node.lineno, "Unsafe Python deserialization sink is used."))
    return found


def _jwt_issuer(inputs: Inputs) -> list[Violation]:
    found: list[Violation] = []
    for module in source_modules(inputs):
        where = source_file(module)
        module_aliases, decode_aliases = _jwt_aliases(module.tree)
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call) or not _is_jwt_decode(node.func, module_aliases, decode_aliases):
                continue
            if any(keyword.arg is None for keyword in node.keywords):
                continue
            issuer = next((keyword.value for keyword in node.keywords if keyword.arg == "issuer"), None)
            issuer_missing = issuer is None
            if isinstance(issuer, ast.Constant):
                issuer_missing = issuer.value is None
            elif issuer is not None:
                continue
            options = _keyword(node, "options")
            disabled: bool | None = False
            if options is not None:
                if not isinstance(options, ast.Dict) or any(key is None for key in options.keys):
                    continue
                disabled = _option_disabled(options, "verify_iss")
            if issuer_missing or disabled is True:
                found.append(
                    source_violation(
                        where, node.lineno, "JWT issuer verification is disabled or has no expected issuer."
                    )
                )
    return found


RULES: tuple[SecurityRule, ...] = (
    SecurityRule(
        rule(
            "QS-AUTH-004",
            "JWT verification without an expected issuer",
            "OAuth2 / JWT",
            "MEDIUM",
            "A recognized PyJWT decode call does not establish an expected issuer, or disables issuer verification.",
            "Pass the expected issuer to jwt.decode and leave verify_iss enabled.",
            "https://pyjwt.readthedocs.io/en/stable/api.html#jwt.decode",
        ),
        _jwt_issuer,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "QS-TLS-003",
            "TLS certificate validation disabled",
            "Transport",
            "HIGH",
            "A recognized Python TLS client call disables certificate-chain validation, or creates an unverified "
            "SSL context.",
            "Keep certificate verification enabled for requests, httpx clients, and SSL contexts.",
            "https://docs.python.org/3/library/ssl.html#ssl.create_default_context",
        ),
        _tls_verification,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "QS-TLS-005",
            "TLS hostname verification disabled",
            "Transport",
            "HIGH",
            "A recognized SSLContext disables hostname verification or uses CERT_NONE for certificate validation.",
            "Keep SSLContext.check_hostname enabled and use CERT_REQUIRED for peer verification.",
            "https://docs.python.org/3/library/ssl.html#ssl.SSLContext.check_hostname",
        ),
        _tls_hostname_verification,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "PT-A08-001",
            "Unsafe Python deserialization sink",
            "A08:2025",
            "HIGH",
            "The source uses pickle, dill, jsonpickle, or an unsafe PyYAML loader. The scan cannot establish whether "
            "the input is trusted.",
            "Use a data-only format such as JSON, or use yaml.safe_load with a safe loader for YAML.",
            "https://owasp.org/www-project-top-ten/",
        ),
        _unsafe_deserialization,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "SEC-AUTH-001",
            "Password encoder must not store credentials in plain text",
            "Authentication",
            "CRITICAL",
            "A passlib CryptContext lists a plaintext scheme: passwords would be stored as typed.",
            "Hash passwords with argon2 or bcrypt and drop the plaintext scheme.",
            _PASSLIB,
        ),
        _contexts(
            lambda n: bool(_PLAINTEXT.intersection(_strings(_keyword(n, "schemes")))),
            "a CryptContext lists a plaintext scheme.",
        ),
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "SEC-AUTH-002",
            "Password encoder should not use a weak or legacy algorithm",
            "Authentication",
            "HIGH",
            "A passlib CryptContext hashes new passwords with a legacy algorithm (MD5, SHA-1, DES based or unsalted).",
            "Make argon2 or bcrypt the default scheme and mark the legacy ones deprecated.",
            _PASSLIB,
        ),
        _contexts(lambda n: _default_scheme(n) in _LEGACY, "a CryptContext hashes new passwords with a legacy scheme."),
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "SEC-AUTH-006",
            "BCrypt password encoder should use an adequate work factor",
            "Authentication",
            "LOW",
            "bcrypt runs with fewer than 10 rounds, which makes offline guessing cheap.",
            "Use at least 12 bcrypt rounds (passlib's default) or argon2.",
            _PASSLIB,
        ),
        _cheap_bcrypt,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "SEC-OAUTH-002",
            "Validate the JWT audience claim",
            "OAuth2 / JWT",
            "INFO",
            "Without audience=, PyJWT rejects tokens with aud, so the risk is tokens without an aud claim; "
            "verify_aud=False disables audience validation; verify_signature=False disables signature verification.",
            "Pass the expected audience to jwt.decode and leave verify_aud and verify_signature enabled.",
            "https://pyjwt.readthedocs.io/en/stable/api.html#jwt.decode",
        ),
        _jwt_audience,
        needs_source=True,
    ),
    SecurityRule(
        rule(
            "SEC-SRC-001",
            "Source code should not hold literal secret values",
            "Configuration",
            "HIGH",
            "The app source holds a literal the secret detectors flag (a token, key or URL credential) or assigns a"
            " literal to a secret-like name. Only the location is reported.",
            "Move the secret to the environment or a secret store and rotate it.",
            "https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html",
        ),
        _literal_secrets,
        needs_source=True,
    ),
)
