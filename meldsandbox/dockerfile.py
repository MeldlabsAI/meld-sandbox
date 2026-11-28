"""Declarative Dockerfile subset translated into runner image-build steps.

Supported: FROM, RUN, ENV, WORKDIR, ARG (defaults only), LABEL, CMD, ENTRYPOINT, USER,
comments and line continuations. COPY/ADD and multi-stage builds are rejected because the
builder has no build context.
"""
import json
import re
import shlex

_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")


class DockerfileError(ValueError):
    pass


def _lines(text):
    buf, start = "", 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not buf and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if not buf:
            start = number
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        yield start, buf.strip()
        buf = ""
    if buf:
        yield start, buf.strip()


def _expand(value, variables):
    def sub(m):
        name = m.group(1) or m.group(3)
        if name in variables:
            return variables[name]
        return m.group(2) or ""
    return _VAR.sub(sub, value)


def _exec_form(arg):
    arg = arg.strip()
    if arg.startswith("["):
        try:
            value = json.loads(arg)
        except json.JSONDecodeError as e:
            raise DockerfileError(f"invalid JSON array: {e}")
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise DockerfileError("exec form must be a JSON array of strings")
        return value
    return ["/bin/sh", "-c", arg]


def _pairs(arg, variables):
    """ENV/LABEL/ARG `k=v k2="v 2"` or legacy `ENV k v`."""
    tokens = shlex.split(arg, posix=True)
    if tokens and "=" not in tokens[0]:
        if len(tokens) < 2:
            raise DockerfileError(f"expected key and value: {arg!r}")
        return {tokens[0]: _expand(arg.split(None, 1)[1].strip(), variables)}
    out = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep or not key:
            raise DockerfileError(f"expected key=value: {token!r}")
        out[key] = _expand(value, variables)
    return out


def parse(text):
    """Return {"base", "steps", "metadata"} for the runner build request."""
    base, steps, labels, variables, build_args = None, [], {}, {}, {}
    for number, line in _lines(text):
        instruction, _, arg = line.partition(" ")
        instruction = instruction.upper()
        arg = arg.strip()
        where = f"line {number}"
        if instruction == "ARG":
            name, sep, default = arg.partition("=")
            if not name.isidentifier():
                raise DockerfileError(f"{where}: invalid ARG {arg!r}")
            if not sep:
                raise DockerfileError(f"{where}: ARG {name} needs a default (build arguments are not supported)")
            variables[name] = build_args[name] = _expand(default.strip().strip('"'), variables)
            continue
        if instruction == "FROM":
            if base is not None:
                raise DockerfileError(f"{where}: multi-stage builds are not supported")
            parts = _expand(arg, variables).split()
            if not parts or len(parts) > 1 and parts[1].upper() != "AS":
                raise DockerfileError(f"{where}: FROM <image> expected")
            if parts[0].startswith("--"):
                raise DockerfileError(f"{where}: FROM flags are not supported")
            base = parts[0]
            continue
        if base is None:
            raise DockerfileError(f"{where}: {instruction} before FROM")
        if instruction == "RUN":
            if arg.startswith("--"):
                raise DockerfileError(f"{where}: RUN flags are not supported")
            command = _exec_form(arg)
            script = command[2] if command[:2] == ["/bin/sh", "-c"] else shlex.join(command)
            # Like Docker, ARG values are visible to RUN but not persisted in the image env.
            exports = "".join(f"export {k}={shlex.quote(v)}; " for k, v in build_args.items() if k not in
                              {kk for s in steps if "env" in s for kk in s["env"]})
            steps.append({"run": exports + script})
        elif instruction == "ENV":
            values = _pairs(arg, variables)
            variables.update(values)
            steps.append({"env": values})
        elif instruction == "WORKDIR":
            path = _expand(arg, variables)
            if not path.startswith("/"):
                raise DockerfileError(f"{where}: WORKDIR must be absolute")
            steps.append({"workdir": path})
        elif instruction == "USER":
            steps.append({"user": _expand(arg, variables)})
        elif instruction == "CMD":
            steps.append({"cmd": _exec_form(arg)})
        elif instruction == "ENTRYPOINT":
            steps.append({"entrypoint": _exec_form(arg)})
        elif instruction == "LABEL":
            labels.update(_pairs(arg, variables))
        elif instruction in ("COPY", "ADD"):
            raise DockerfileError(f"{where}: {instruction} is not supported (no build context); "
                                  "upload files after creation or fetch them with RUN")
        elif instruction in ("EXPOSE", "VOLUME", "STOPSIGNAL", "HEALTHCHECK", "SHELL", "ONBUILD", "MAINTAINER"):
            raise DockerfileError(f"{where}: {instruction} is not supported")
        else:
            raise DockerfileError(f"{where}: unknown instruction {instruction}")
    if base is None:
        raise DockerfileError("Dockerfile has no FROM")
    return {"base": base, "steps": steps, "metadata": {"labels": labels}}
