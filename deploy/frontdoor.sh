#!/usr/bin/env bash
# The cluster's front door, on the hub's Pi: NGINX on :443 with a certificate
# from the cluster's own CA, and Authelia (password + TOTP) deciding who gets
# in. The pimon hub behind it takes the signed-in user and groups from NGINX
# (hub.yaml proxy_auth), trusting them only with a shared secret.
#
#   browser ──https──▶ NGINX :443 ──auth_request──▶ Authelia 127.0.0.1:9091
#                         │ Remote-User/Groups + X-Pimon-Proxy-Secret
#                         └──────────────▶ pimon hub 127.0.0.1:8080
#
# Idempotent: re-running keeps the CA, Authelia's secrets and users, and the
# proxy secret; it renews the certificate when under 30 days remain and
# re-writes the NGINX and Authelia config. Run as root from the repository.
set -euo pipefail

AUTHELIA_VERSION="v4.39.28"
# GitHub's asset digests for the release (the amd64 one matches CloudProject's pin).
declare -A AUTHELIA_SHA256=(
    [arm64]="089f3f8bdcba962024e15283811256cea28032d1cdccc56cf4e4c1b284022faa"
    [amd64]="e8ad9ff965cbf3b93138945e13cb4b7874c999c254772b2bb77952863177699c"
)

DOMAIN="pi.home.arpa"
APP_HOST=""
AUTH_HOST=""
HUB="127.0.0.1:8080"
KISMET="127.0.0.1:2501"
KISMET_GROUP="admins"
LAN=""
FIREWALL=1
RENEW=0
REINSTALL=0
STAGE=""

usage() {
    cat <<EOF
Usage: sudo $(basename "$0") [--domain DOMAIN] [--app-host FQDN] [--auth-host FQDN]
                              [--hub HOST:PORT] [--allow-from CIDR] [--no-firewall]
                              [--renew-cert] [--reinstall-authelia] [--stage DIR]

  --domain DOMAIN       the cluster's DNS domain (default ${DOMAIN}). The CA may
                        only issue names under it; Authelia's cookie covers it.
  --app-host FQDN       the dashboard's name (default pimon.DOMAIN)
  --auth-host FQDN      the sign-in portal's name (default auth.DOMAIN)
  --hub HOST:PORT       where the pimon hub listens (default ${HUB})
  --kismet HOST:PORT    where Kismet listens on this host (default ${KISMET});
                        proxied at https://APP_HOST/kismet/ for the Kismet card
  --kismet-group NAME   Authelia group allowed into Kismet (default ${KISMET_GROUP})
  --allow-from CIDR     who may reach 80/443 through ufw (default: this host's
                        LAN subnet, e.g. 192.168.1.0/24)
  --no-firewall         do not touch ufw
  --renew-cert          issue a new certificate even if the current one is fine
  --reinstall-authelia  download and verify the Authelia binary again
  --stage DIR           preview: write every file under DIR instead of /, and
                        install, start or change nothing on this host

Steps: (1) packages, (2) the CA: a root (P-384, passphrase-protected, 10 years)
and an issuing CA (P-256, 5 years), both limited to DOMAIN, (3) a certificate
for the two names, (4) Authelia, (5) the proxy secret and hub.yaml proxy_auth,
(6) NGINX, (7) ufw. Then add DNS records and trust the root CA on your devices:
the script prints what to do.
EOF
}

log() { printf 'frontdoor: %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --app-host) APP_HOST="${2:-}"; shift 2 ;;
        --auth-host) AUTH_HOST="${2:-}"; shift 2 ;;
        --hub) HUB="${2:-}"; shift 2 ;;
        --kismet) KISMET="${2:-}"; shift 2 ;;
        --kismet-group) KISMET_GROUP="${2:-}"; shift 2 ;;
        --allow-from) LAN="${2:-}"; shift 2 ;;
        --no-firewall) FIREWALL=0; shift ;;
        --renew-cert) RENEW=1; shift ;;
        --reinstall-authelia) REINSTALL=1; shift ;;
        --stage) STAGE="${2:-}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) log "unknown option: $1"; usage >&2; exit 2 ;;
    esac
done

NAME_RE='^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'
[[ "${DOMAIN}" =~ ${NAME_RE} ]] || die "--domain must be a lower-case DNS name with a dot, e.g. pi.home.arpa"
APP_HOST="${APP_HOST:-pimon.${DOMAIN}}"
AUTH_HOST="${AUTH_HOST:-auth.${DOMAIN}}"
for h in "${APP_HOST}" "${AUTH_HOST}"; do
    [[ "${h}" =~ ${NAME_RE} && "${h}" == *".${DOMAIN}" ]] \
        || die "${h} must be a lower-case name under ${DOMAIN} (the CA can only issue those)"
done
[[ "${APP_HOST}" != "${AUTH_HOST}" ]] || die "--app-host and --auth-host must differ"
HUB_RE='^[][A-Za-z0-9.:-]+:[0-9]{1,5}$'
[[ "${HUB}" =~ ${HUB_RE} ]] || die "--hub must be HOST:PORT"
[[ "${KISMET}" =~ ${HUB_RE} ]] || die "--kismet must be HOST:PORT"
[[ "${KISMET_GROUP}" =~ ^[a-zA-Z0-9_-]+$ ]] || die "--kismet-group must be a group name"
if [[ -n "${STAGE}" ]]; then
    mkdir -p "${STAGE}"
    STAGE="$(cd "${STAGE}" && pwd)"
    log "staging into ${STAGE}: nothing on this host is installed, started or changed"
else
    [[ "${EUID}" -eq 0 ]] || die "run as root: sudo $0"
fi

# Every path goes through R so --stage writes under its directory instead.
R="${STAGE}"
PIMON_ETC="/etc/pimon"
CA_DIR="${PIMON_ETC}/ca"
TLS_DIR="${PIMON_ETC}/tls/${APP_HOST}"
ROOT_PUB="${PIMON_ETC}/${DOMAIN}-root-ca.crt"
# NGINX's workers (www-data) can't enter /etc/pimon: serve a public copy.
WEB_CA="/usr/local/share/pimon/${DOMAIN}-root-ca.crt"
PROXY_SECRET="${PIMON_ETC}/proxy.secret"
HUB_YAML="${PIMON_ETC}/hub.yaml"
AUTHELIA_BIN="/usr/local/bin/authelia"
AUTHELIA_ETC="/etc/authelia"
AUTHELIA_VAR="/var/lib/authelia"
AUTHELIA_UNIT="/etc/systemd/system/authelia.service"
NGINX_SITE="/etc/nginx/sites-available/pimon-frontdoor.conf"
NGINX_SECRET_INC="/etc/nginx/pimon-proxy-secret.conf"
CERT_DAYS=397  # browsers' limit for server certificates

# Questions come from the terminal even when stdin is a pipe; else stdin.
if (: <"${TTY}") 2>/dev/null; then TTY=/dev/tty; else TTY=/dev/stdin; fi

WORK="$(umask 077 && mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

staged() { [[ -n "${STAGE}" ]]; }

# Create a file with its final owner and mode before any content lands, so a
# secret never sits in a readable file even briefly; content comes on stdin.
write_file() {  # mode owner:group path
    local mode="$1" owner="$2" path="${R}$3"
    mkdir -p "$(dirname "${path}")"
    (umask 077 && : >"${path}")
    staged || chown "${owner}" "${path}"
    chmod "${mode}" "${path}"
    cat >"${path}"
}

# ---------------------------------------------------------------- 1. packages

install_packages() {
    local missing=()
    for p in nginx openssl curl; do
        command -v "${p}" >/dev/null 2>&1 || missing+=("${p}")
    done
    [[ ${#missing[@]} -eq 0 ]] && return
    if staged; then
        log "would install: ${missing[*]}"
        return
    fi
    log "installing ${missing[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
}

# ---------------------------------------------------------------- 2. the CA

# Ask once for the root key's passphrase; openssl reads it from a pipe, so it
# is never on a command line or in the environment.
read_passphrase() {  # confirm(0/1)
    local p1 p2
    read -rs -p "Root CA passphrase: " p1 <"${TTY}"
    echo >&2
    [[ ${#p1} -ge 12 ]] || die "the passphrase must be at least 12 characters"
    if [[ "$1" -eq 1 ]]; then
        read -rs -p "Repeat it: " p2 <"${TTY}"
        echo >&2
        [[ "${p1}" == "${p2}" ]] || die "the passphrases do not match"
    fi
    PASS="${p1}"
}

serial() { echo "0x$(openssl rand -hex 16)"; }

make_ca() {
    local ca="${R}${CA_DIR}"
    mkdir -p "${ca}"
    chmod 700 "${ca}"
    if [[ -s "${ca}/intermediate.crt" && -s "${ca}/intermediate.key" ]]; then
        log "CA: keeping the existing CA in ${CA_DIR}"
        return
    fi
    local nc="critical,permitted;DNS:${DOMAIN}"
    cat >"${WORK}/ca.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
[dn]
[root]
basicConstraints = critical,CA:TRUE,pathlen:1
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
nameConstraints = ${nc}
[issuing]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
nameConstraints = ${nc}
EOF
    if [[ ! -s "${ca}/root.crt" ]]; then
        log "CA: creating the root (ECDSA P-384, 10 years, only names under ${DOMAIN})"
        log "  its key is encrypted with a passphrase you choose now; you need it again"
        log "  only to replace the issuing CA (every 5 years). Keep it somewhere safe."
        read_passphrase 1
        openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-384 \
            -aes-256-cbc -pass fd:3 -out "${ca}/root.key" 3< <(printf '%s\n' "${PASS}")
        chmod 600 "${ca}/root.key"
        openssl req -x509 -new -key "${ca}/root.key" -passin fd:3 -sha384 \
            -days 3650 -set_serial "$(serial)" -config "${WORK}/ca.cnf" \
            -extensions root -subj "/O=${DOMAIN}/CN=${DOMAIN} Root CA" \
            -out "${ca}/root.crt" 3< <(printf '%s\n' "${PASS}")
    else
        log "CA: the root exists; creating a new issuing CA needs its passphrase"
        read_passphrase 0
    fi
    log "CA: creating the issuing CA (ECDSA P-256, 5 years)"
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 \
        -out "${ca}/intermediate.key"
    chmod 600 "${ca}/intermediate.key"
    openssl req -new -key "${ca}/intermediate.key" -config "${WORK}/ca.cnf" \
        -subj "/O=${DOMAIN}/CN=${DOMAIN} Issuing CA" -out "${WORK}/issuing.csr"
    openssl x509 -req -in "${WORK}/issuing.csr" -CA "${ca}/root.crt" \
        -CAkey "${ca}/root.key" -passin fd:3 -set_serial "$(serial)" -sha384 \
        -days 1826 -extfile "${WORK}/ca.cnf" -extensions issuing \
        -out "${ca}/intermediate.crt" 3< <(printf '%s\n' "${PASS}")
    PASS=""
    openssl verify -CAfile "${ca}/root.crt" "${ca}/intermediate.crt" >/dev/null \
        || die "the new issuing CA does not verify against the root"
}

publish_root() {
    install -D -m 644 "${R}${CA_DIR}/root.crt" "${R}${ROOT_PUB}"
    install -d -m 755 "${R}$(dirname "${WEB_CA}")"
    install -m 644 "${R}${CA_DIR}/root.crt" "${R}${WEB_CA}"
    staged && return
    # This host trusts its own CA too (curl, Python, the agents' checks later).
    install -D -m 644 "${R}${CA_DIR}/root.crt" \
        "/usr/local/share/ca-certificates/${DOMAIN}-root-ca.crt"
    # Its rehash step warns about the bundle file every time: not an error.
    update-ca-certificates >/dev/null 2>&1 || die "update-ca-certificates failed"
}

# ---------------------------------------------------------------- 3. the certificate

cert_ok() {
    local crt="${R}${TLS_DIR}/cert.pem" san
    [[ -s "${crt}" ]] || return 1
    openssl x509 -in "${crt}" -noout -checkend $((30 * 86400)) >/dev/null 2>&1 || return 1
    san="$(openssl x509 -in "${crt}" -noout -ext subjectAltName 2>/dev/null)"
    for h in "${APP_HOST}" "${AUTH_HOST}"; do
        grep -qE "DNS:${h//./\\.}(,|$)" <<<"${san}" || return 1
    done
    openssl verify -CAfile "${R}${CA_DIR}/root.crt" -untrusted "${R}${CA_DIR}/intermediate.crt" \
        "${crt}" >/dev/null 2>&1
}

issue_cert() {
    local dir="${R}${TLS_DIR}" ca="${R}${CA_DIR}"
    if [[ "${RENEW}" -eq 0 ]] && cert_ok; then
        log "certificate: keeping ${TLS_DIR}/cert.pem (more than 30 days left, right names)"
        return
    fi
    log "certificate: issuing for ${APP_HOST} and ${AUTH_HOST} (${CERT_DAYS} days)"
    mkdir -p "${dir}"
    chmod 755 "${dir}"
    cat >"${WORK}/leaf.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
[dn]
[leaf]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:${APP_HOST},DNS:${AUTH_HOST}
EOF
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "${WORK}/key.pem"
    openssl req -new -key "${WORK}/key.pem" -config "${WORK}/leaf.cnf" \
        -subj "/CN=${APP_HOST}" -out "${WORK}/leaf.csr"
    openssl x509 -req -in "${WORK}/leaf.csr" -CA "${ca}/intermediate.crt" \
        -CAkey "${ca}/intermediate.key" -set_serial "$(serial)" -sha256 \
        -days "${CERT_DAYS}" -extfile "${WORK}/leaf.cnf" -extensions leaf \
        -out "${WORK}/cert.pem"
    install -m 600 "${WORK}/key.pem" "${dir}/key.pem"
    install -m 644 "${WORK}/cert.pem" "${dir}/cert.pem"
    cat "${WORK}/cert.pem" "${ca}/intermediate.crt" >"${dir}/fullchain.pem"
    chmod 644 "${dir}/fullchain.pem"
    cert_ok || die "the new certificate does not verify against the CA"
    CERT_CHANGED=1
}

# ---------------------------------------------------------------- 4. Authelia

authelia_arch() {
    case "$(uname -m)" in
        aarch64|arm64) echo arm64 ;;
        x86_64|amd64) echo amd64 ;;
        *) die "no pinned Authelia build for $(uname -m)" ;;
    esac
}

install_authelia_binary() {
    if staged; then
        log "would install Authelia ${AUTHELIA_VERSION} to ${AUTHELIA_BIN}"
        return
    fi
    if [[ "${REINSTALL}" -eq 0 && -x "${AUTHELIA_BIN}" ]] \
       && "${AUTHELIA_BIN}" --version 2>/dev/null | grep -q "${AUTHELIA_VERSION}"; then
        log "Authelia: ${AUTHELIA_VERSION} already installed"
        return
    fi
    local arch sum url
    arch="$(authelia_arch)"
    sum="${AUTHELIA_SHA256[${arch}]}"
    url="https://github.com/authelia/authelia/releases/download/${AUTHELIA_VERSION}/authelia-${AUTHELIA_VERSION}-linux-${arch}.tar.gz"
    log "Authelia: downloading ${AUTHELIA_VERSION} (${arch}) and checking it against the pinned sha256"
    curl -fsSL --proto '=https' "${url}" -o "${WORK}/authelia.tar.gz" || die "download failed: ${url}"
    echo "${sum}  ${WORK}/authelia.tar.gz" | sha256sum -c --quiet - \
        || die "Authelia's checksum does not match the pinned one: refusing to install it"
    mkdir -p "${WORK}/authelia"
    tar -xzf "${WORK}/authelia.tar.gz" -C "${WORK}/authelia"
    local bin
    bin="$(find "${WORK}/authelia" -maxdepth 2 -type f \( -name "authelia-linux-${arch}" -o -name authelia \) | head -1)"
    [[ -n "${bin}" ]] || die "the Authelia archive has no binary in it"
    install -m 755 -o root -g root "${bin}" "${AUTHELIA_BIN}"
    log "Authelia: installed $("${AUTHELIA_BIN}" --version | head -1)"
}

setup_authelia() {
    if ! staged && ! id -u authelia >/dev/null 2>&1; then
        log "Authelia: creating the authelia service user"
        useradd --system --home-dir "${AUTHELIA_VAR}" --shell /usr/sbin/nologin authelia
    fi
    local owner="authelia:authelia"
    install -d -m 755 "${R}${AUTHELIA_ETC}"
    install -d -m 700 "${R}${AUTHELIA_ETC}/secrets"
    install -d -m 750 "${R}${AUTHELIA_VAR}"
    if ! staged; then
        chown "${owner}" "${AUTHELIA_ETC}/secrets" "${AUTHELIA_VAR}"
    fi

    for s in session storage jwt; do
        if [[ ! -s "${R}${AUTHELIA_ETC}/secrets/${s}" ]]; then
            log "Authelia: generating its ${s} secret"
            openssl rand -hex 48 | write_file 600 "${owner}" "${AUTHELIA_ETC}/secrets/${s}"
        fi
    done

    local users="${AUTHELIA_ETC}/users.yml"
    if [[ -s "${R}${users}" ]]; then
        log "Authelia: keeping the users in ${users}"
    elif staged; then
        log "would ask for the first user and write ${users}"
    else
        log "Authelia: no users yet. Add yourself (you will be an admin in pimon):"
        local u dn em hash
        read -r -p "  username: " u <"${TTY}"
        [[ "${u}" =~ ^[a-z][a-z0-9_.-]{0,31}$ ]] || die "username: lower-case letters, digits, _ . -"
        read -r -p "  display name: " dn <"${TTY}"
        read -r -p "  email (Authelia's address for you; nothing is sent): " em <"${TTY}"
        [[ "${em}" =~ ^[^@[:space:]]+@[^@[:space:]]+$ ]] || die "that is not an email address"
        log "  now type a password for ${u} and press Enter (nothing shows as you type)."
        log "  Authelia hashes it (argon2id); it is never stored or shown in clear."
        # Authelia insists on a terminal for its prompt, but its output must be
        # captured for the hash: script(1) gives it a pseudo-terminal of its own.
        # shellcheck disable=SC2016  # a literal $argon2id$, not an expansion
        hash="$(script -qec "${AUTHELIA_BIN} crypto hash generate argon2 --no-confirm" /dev/null \
            <"${TTY}" | tr -d '\r' | grep -oE '\$argon2id\$[^ ]+' | head -1)"
        [[ "${hash}" == \$argon2id\$* ]] || die "Authelia did not produce a password hash"
        write_file 640 "root:authelia" "${users}" <<EOF
# Authelia users for ${DOMAIN}. Passwords are argon2id hashes from
# 'authelia crypto hash generate argon2'. pimon maps groups to roles:
#   admins -> admin, operators -> operator, viewers -> viewer
users:
  ${u}:
    disabled: false
    displayname: "${dn//\"/}"
    password: "${hash}"
    email: "${em}"
    groups:
      - admins
EOF
        log "Authelia: added ${u} (group admins)"
    fi

    log "Authelia: writing ${AUTHELIA_ETC}/configuration.yml"
    write_file 640 "root:authelia" "${AUTHELIA_ETC}/configuration.yml" <<EOF
# Written by pimon deploy/frontdoor.sh; re-running it rewrites this file.
# Secrets come from *_FILE variables in the systemd unit, not from here.
theme: auto
server:
  address: 'tcp://127.0.0.1:9091'
log:
  level: info
totp:
  issuer: '${DOMAIN}'
authentication_backend:
  file:
    path: '${AUTHELIA_ETC}/users.yml'
    password:
      algorithm: argon2
access_control:
  default_policy: deny
  rules:
    # Kismet (the capture UI) is for admins only; everything else on the
    # dashboard is decided by pimon's own role mapping.
    - domain: '${APP_HOST}'
      resources: ['^/kismet(/.*)?$']
      subject: ['group:${KISMET_GROUP}']
      policy: two_factor
    - domain: '${APP_HOST}'
      policy: two_factor
session:
  cookies:
    - domain: '${DOMAIN}'
      name: 'authelia_session_pimon'
      authelia_url: 'https://${AUTH_HOST}'
      default_redirection_url: 'https://${APP_HOST}'
      expiration: '8 hours'
      inactivity: '1 hour'
storage:
  local:
    path: '${AUTHELIA_VAR}/db.sqlite3'
notifier:
  # No mail server: one-time codes (e.g. to register TOTP) are written here.
  filesystem:
    filename: '${AUTHELIA_VAR}/notification.txt'
identity_validation:
  reset_password:
    jwt_lifespan: '5 minutes'
EOF

    write_file 644 root:root "${AUTHELIA_UNIT}" <<EOF
[Unit]
Description=Authelia sign-in for ${DOMAIN} (pimon front door)
After=network.target

[Service]
User=authelia
Group=authelia
ExecStart=${AUTHELIA_BIN} --config ${AUTHELIA_ETC}/configuration.yml
Environment=AUTHELIA_SESSION_SECRET_FILE=${AUTHELIA_ETC}/secrets/session
Environment=AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE=${AUTHELIA_ETC}/secrets/storage
Environment=AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE=${AUTHELIA_ETC}/secrets/jwt
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ReadWritePaths=${AUTHELIA_VAR}

[Install]
WantedBy=multi-user.target
EOF
    staged && return
    log "Authelia: validating the configuration"
    sudo -u authelia env \
        AUTHELIA_SESSION_SECRET_FILE="${AUTHELIA_ETC}/secrets/session" \
        AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE="${AUTHELIA_ETC}/secrets/storage" \
        AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE="${AUTHELIA_ETC}/secrets/jwt" \
        "${AUTHELIA_BIN}" validate-config --config "${AUTHELIA_ETC}/configuration.yml" \
        || die "Authelia rejected its configuration (above)"
    systemctl daemon-reload
    systemctl enable --quiet authelia.service
    systemctl restart authelia.service
    sleep 2
    systemctl is-active --quiet authelia.service \
        || die "Authelia did not start: journalctl -u authelia -n 50"
    log "Authelia: running on 127.0.0.1:9091"
}

# ---------------------------------------------------------------- 5. proxy secret + hub

setup_proxy_secret() {
    if [[ ! -s "${R}${PROXY_SECRET}" ]]; then
        log "hub: generating the proxy secret ${PROXY_SECRET}"
        openssl rand -hex 32 | write_file 640 root:pimon "${PROXY_SECRET}"
    fi
    local secret
    secret="$(tr -d '[:space:]' <"${R}${PROXY_SECRET}")"
    [[ ${#secret} -ge 32 ]] || die "${PROXY_SECRET} is too short"
    # Root-only: NGINX's master process reads it; its workers and users can't.
    printf 'proxy_set_header X-Pimon-Proxy-Secret "%s";\n' "${secret}" \
        | write_file 600 root:root "${NGINX_SECRET_INC}"
}

configure_hub() {
    local cfg="${R}${HUB_YAML}" add=""
    if [[ ! -s "${cfg}" ]]; then
        log "hub: no ${HUB_YAML} here; add this to the hub's config yourself:"
        log "  proxy_auth: {secret_file: ${PROXY_SECRET}}"
        log "  ca_file: ${ROOT_PUB}"
        return
    fi
    if ! grep -qE '^proxy_auth:' "${cfg}"; then
        add+="# Sign-in through NGINX + Authelia on this host. The password login
# ('auth') now works only from this host (ssh -L tunnel).
proxy_auth:
  secret_file: ${PROXY_SECRET}
"
    fi
    if ! grep -qE '^ca_file:' "${cfg}"; then
        add+="# The cluster CA: join commands pin its fingerprint.
ca_file: ${ROOT_PUB}
"
    fi
    if [[ -z "${add}" ]]; then
        log "hub: ${HUB_YAML} already has proxy_auth and ca_file; leaving it as it is"
        return
    fi
    log "hub: adding to ${HUB_YAML}: $(grep -oE '^[a-z_]+:' <<<"${add}" | tr '\n' ' ')"
    cp -p "${cfg}" "${cfg}.pre-frontdoor"
    [[ -z "$(tail -c1 "${cfg}")" ]] || echo >>"${cfg}"
    printf '\n# Added by deploy/frontdoor.sh.\n%s' "${add}" >>"${cfg}"
    staged && return
    if ! /opt/pimon/venv/bin/pimon-hub check-config --config "${HUB_YAML}" >/dev/null; then
        mv "${cfg}.pre-frontdoor" "${cfg}"
        die "pimon-hub rejected the new config; restored ${HUB_YAML}"
    fi
    HUB_CHANGED=1
}

# ---------------------------------------------------------------- 6. NGINX

identity_headers() {  # how a protected location hands the person to the hub
    cat <<'EOF'
        auth_request_set $pimon_user   $upstream_http_remote_user;
        auth_request_set $pimon_groups $upstream_http_remote_groups;
        auth_request_set $pimon_name   $upstream_http_remote_name;
        proxy_set_header Remote-User   $pimon_user;
        proxy_set_header Remote-Groups $pimon_groups;
        proxy_set_header Remote-Name   $pimon_name;
EOF
}

upstream_headers() {
    cat <<EOF
        include ${NGINX_SECRET_INC};
        proxy_pass http://${HUB};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
EOF
}

# Another enabled site already claims default_server: two would fail nginx -t.
other_default_server() {
    local f
    for f in "${R}/etc/nginx/sites-enabled/"* "${R}/etc/nginx/conf.d/"*.conf; do
        [[ -e "${f}" ]] || continue
        [[ "$(basename "${f}")" == pimon-frontdoor.conf ]] && continue
        grep -qE 'listen[^;]*default_server' "${f}" && return 0
    done
    return 1
}

# Any other name, or the bare IP: send people to the dashboard's name. Authelia
# works only on its own name (by IP its portal says "There was an issue
# retrieving the current user state"), so only the root CA is served here.
render_default() {
    local tls="${TLS_DIR}"
    cat <<EOF

server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    location = /ca.crt {
        alias ${WEB_CA};
        default_type application/x-x509-ca-cert;
    }
    location / {
        return 301 https://${APP_HOST}/;
    }
}

server {
    listen 443 ssl default_server;
    listen [::]:443 ssl default_server;
    server_name _;
    ssl_certificate     ${tls}/fullchain.pem;
    ssl_certificate_key ${tls}/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    return 301 https://${APP_HOST}/;
}
EOF
}

render_site() {
    local tls="${TLS_DIR}"
    cat <<EOF
# Written by pimon deploy/frontdoor.sh; re-running it rewrites this file.

# Kismet's web UI is WebSocket-driven; let the Upgrade header through.
map \$http_upgrade \$pimon_connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    listen [::]:80;
    server_name ${APP_HOST} ${AUTH_HOST};
    # The root CA, for devices to trust (check its fingerprint before you do).
    location = /ca.crt {
        alias ${WEB_CA};
        default_type application/x-x509-ca-cert;
    }
    location / {
        return 301 https://\$host\$request_uri;
    }
}

# The sign-in portal.
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name ${AUTH_HOST};
    ssl_certificate     ${tls}/fullchain.pem;
    ssl_certificate_key ${tls}/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:PIMONTLS:10m;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://127.0.0.1:9091;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}

# The pimon dashboard, for signed-in people only.
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name ${APP_HOST};
    ssl_certificate     ${tls}/fullchain.pem;
    ssl_certificate_key ${tls}/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:PIMONTLS:10m;
    add_header Strict-Transport-Security "max-age=31536000" always;
    client_max_body_size 2m;

    # Ask Authelia about each request. Its session cookie is the credential:
    # any Authorization header would make Authelia try that instead.
    location = /internal/authelia/authz {
        internal;
        proxy_pass http://127.0.0.1:9091/api/authz/auth-request;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Authorization "";
        proxy_set_header X-Original-Method \$request_method;
        proxy_set_header X-Original-URL \$scheme://\$http_host\$request_uri;
        proxy_set_header X-Forwarded-For \$remote_addr;
    }

    # A new Pi joining the cluster can't sign in: the join code is its
    # credential, checked by the hub. Still carries the secret, so the hub
    # trusts X-Real-IP (the Pi's real address) on it.
    location = /api/join {
        proxy_set_header Remote-User "";
        proxy_set_header Remote-Groups "";
$(upstream_headers)
    }

    location = /healthz {
        proxy_pass http://${HUB};
    }

    # API calls: a lapsed session gets a plain 401 (the dashboard reloads and
    # signs in again), not a redirect that fetch() can't follow cross-origin.
    location /api/ {
        auth_request /internal/authelia/authz;
$(identity_headers)
$(upstream_headers)
        proxy_read_timeout 300s;
    }

    # Disk image uploads (several GB): no size limit, streamed straight to
    # the hub rather than spooled to NGINX's own disk first.
    location = /api/images/upload {
        auth_request /internal/authelia/authz;
$(identity_headers)
$(upstream_headers)
        client_max_body_size 0;
        proxy_request_buffering off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # Kismet capture UI, proxied straight to Kismet (not the hub). Authelia
    # allows only the ${KISMET_GROUP} group here (see access_control). Kismet
    # is on loopback and serves itself under /kismet/ (httpd_uri_prefix); the
    # dashboard shows it in a frame, so its X-Frame-Options is dropped and
    # framing is confined to this origin.
    #
    # The X-Proxy-Dir / X-Scheme headers (and the trailing slash on kismet/)
    # are what Kismet's web UI reads to build its own asset, API and websocket
    # URLs under the prefix — without them the UI requests root-relative paths
    # that miss Kismet and 404 against the hub. This matches Kismet's own
    # documented nginx example for subpath hosting.
    location /kismet/ {
        auth_request /internal/authelia/authz;
        auth_request_set \$pimon_redirect \$upstream_http_location;
        error_page 401 =302 \$pimon_redirect;
        proxy_pass http://${KISMET};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$pimon_connection_upgrade;
        proxy_set_header Host \$http_host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Scheme \$scheme;
        proxy_set_header X-Proxy-Dir kismet/;
        add_header X-Proxy-Dir kismet/;
        client_max_body_size 0;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_buffering off;
        proxy_hide_header X-Frame-Options;
        add_header Content-Security-Policy "frame-ancestors https://${APP_HOST}" always;
    }

    location / {
        auth_request /internal/authelia/authz;
        auth_request_set \$pimon_redirect \$upstream_http_location;
        error_page 401 =302 \$pimon_redirect;
$(identity_headers)
$(upstream_headers)
    }
}
EOF
}

port_taken_by_other() {  # port
    staged && return 1
    ss -Hltnp "sport = :$1" 2>/dev/null | grep -v '"nginx"' | grep -q .
}

check_ports() {
    local p
    for p in 80 443; do
        if port_taken_by_other "${p}"; then
            log "something other than nginx already listens on port ${p}:"
            ss -Hltnp "sport = :${p}" | sed 's/^/  /' >&2
            die "free port ${p} (stop or move that service), then re-run"
        fi
    done
}

setup_nginx() {
    log "nginx: writing ${NGINX_SITE}"
    mkdir -p "${R}/etc/nginx/sites-enabled"
    # Drop Debian's stock welcome site (only the untouched symlink to it), so
    # it doesn't count as another default server.
    if [[ "$(readlink "${R}/etc/nginx/sites-enabled/default" 2>/dev/null)" == /etc/nginx/sites-available/default ]]; then
        rm -f "${R}/etc/nginx/sites-enabled/default"
    fi
    if other_default_server; then
        log "nginx: another site is the default server; access by IP goes there, not to pimon"
        render_site | write_file 644 root:root "${NGINX_SITE}"
    else
        { render_site; render_default; } | write_file 644 root:root "${NGINX_SITE}"
    fi
    ln -sfn "${NGINX_SITE}" "${R}/etc/nginx/sites-enabled/pimon-frontdoor.conf"
    staged && return
    nginx -t 2>&1 | sed 's/^/  /' >&2
    nginx -t >/dev/null 2>&1 || die "nginx rejected the configuration; it was not reloaded"
    systemctl enable --quiet nginx
    if systemctl is-active --quiet nginx; then
        systemctl reload nginx
    else
        systemctl start nginx
    fi
    log "nginx: serving https://${APP_HOST} and https://${AUTH_HOST}"
}

# ---------------------------------------------------------------- 7. firewall

lan_subnet() {
    local dev
    dev="$(ip -o -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')"
    [[ -n "${dev}" ]] || return 1
    ip -o -4 route show dev "${dev}" proto kernel scope link 2>/dev/null | awk '{print $1; exit}'
}

setup_firewall() {
    if [[ "${FIREWALL}" -eq 0 ]] || staged; then
        return
    fi
    if ! command -v ufw >/dev/null 2>&1 || ! ufw status 2>/dev/null | grep -q '^Status: active'; then
        log "ufw: not active; no rules added"
        return
    fi
    local src="${LAN:-$(lan_subnet || true)}"
    [[ -n "${src}" ]] || { log "ufw: could not work out the LAN; re-run with --allow-from CIDR"; return; }
    for p in 80 443; do
        ufw allow from "${src}" to any port "${p}" proto tcp comment "pimon front door" >/dev/null
    done
    log "ufw: 80/tcp and 443/tcp open to ${src}"
}

# ---------------------------------------------------------------- main

CERT_CHANGED=0
HUB_CHANGED=0
check_ports
install_packages
make_ca
publish_root
issue_cert
install_authelia_binary
setup_authelia
setup_proxy_secret
configure_hub
setup_nginx
setup_firewall
if [[ "${HUB_CHANGED}" -eq 1 ]]; then
    log "hub: restarting pimon-hub to pick up proxy_auth"
    systemctl restart pimon-hub
fi
if [[ "${CERT_CHANGED}" -eq 1 ]] && ! staged && systemctl is-active --quiet nginx; then
    systemctl reload nginx
fi

if staged; then
    ip4="<this Pi's address>"
else
    ip4="$(hostname -I | awk '{print $1}')"
fi
fp="$(openssl x509 -in "${R}${CA_DIR}/root.crt" -noout -fingerprint -sha256 | cut -d= -f2)"
cat >&2 <<EOF

Done. Three things to finish, once:

1. DNS. In pimon, open the unbound Records page of the DNS server and add:
     local zone  ${DOMAIN}   static
     ${APP_HOST}   A  ${ip4}
     ${AUTH_HOST}  A  ${ip4}

2. Trust the root CA on each device you browse from. Fetch it from
     http://${APP_HOST}/ca.crt     (or copy ${ROOT_PUB})
   and check its SHA-256 fingerprint is exactly:
     ${fp}
   then import it as a trusted root (Windows: certmgr.msc > Trusted Root;
   macOS: Keychain Access, then set to Always Trust; Firefox: Settings >
   Certificates > Import; Linux: /usr/local/share/ca-certificates/ +
   update-ca-certificates). It can only vouch for names under ${DOMAIN}.

3. Sign in at https://${APP_HOST}. The first time, Authelia asks you to
   register a TOTP app: it writes a one-time code to
     ${AUTHELIA_VAR}/notification.txt      (sudo cat it on this Pi)

Add people to ${AUTHELIA_ETC}/users.yml (groups: admins, operators, viewers).
The password login still works from this Pi only:
  ssh -L 18080:127.0.0.1:8080 <this Pi>, then http://127.0.0.1:18080
EOF
