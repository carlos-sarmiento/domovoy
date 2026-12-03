FROM ghcr.io/astral-sh/uv:python3.14-bookworm

WORKDIR /usr/src/app

COPY pyproject.toml uv.lock README.md  ./

# Install the exact versions from uv.lock. The project itself is left out of the
# export and everything is installed with --no-deps: domovoy-typing depends on
# domovoy, and resolving that would pull an old domovoy release from PyPI.
RUN uv export --frozen --no-default-groups --no-emit-project -o requirements.txt \
    && uv pip install --system --no-deps -r requirements.txt

COPY domovoy ./domovoy

RUN uv pip install --system --no-deps -e .

WORKDIR /config

CMD [ "uv", "run", "/usr/src/app/domovoy/cli.py", "--config", "/config/config.yml" ]