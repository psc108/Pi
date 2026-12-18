#!/usr/bin/env bash
# kiwix-serve with a library file that pimon's ZIM downloads keep up to date.
# Safe to run again.
set -euo pipefail

readonly UNIT_FILE=/etc/systemd/system/kiwix-serve.service
readonly PORT=8090
readonly DIR="${OPT_LIBRARY_DIR%/}"
readonly LIBRARY="${DIR}/library.xml"

die() { echo "ERROR: $*" >&2; exit 1; }

check_dir() {
    case "/${DIR}/" in
        */../* | */./*) die "Library folder must not contain . or .. parts" ;;
    esac
    case "${DIR}" in
        "" | /bin | /boot | /dev | /etc | /lib | /proc | /root | /run | /sbin | /sys | /usr \
            | /var | /boot/* | /dev/* | /etc/* | /proc/* | /run/* | /sys/* | /usr/*)
            die "${DIR} is a system folder: use one of your own, e.g. /srv/kiwix" ;;
        # pimon's helper is kept out of home folders, so it couldn't list or
        # delete the files there.
        /home | /home/*)
            die "pimon can't manage files under /home: use /srv, or a disk under /mnt or /media" ;;
    esac
    if [[ -e "${DIR}" && ! -d "${DIR}" ]]; then
        die "${DIR} exists and is not a folder"
    fi
}

setup_user() {
    id kiwix >/dev/null 2>&1 \
        || useradd --system --user-group --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin kiwix
}

# The library file lists the ZIM files kiwix-serve offers. pimon rebuilds it
# after each download; here it only has to exist, with what is already there.
setup_library() {
    local tmp
    local -a zims=()
    install -d -m 0755 "${DIR}"
    [[ -f "${LIBRARY}" ]] && return
    shopt -s nullglob
    zims=("${DIR}"/*.zim)
    shopt -u nullglob
    tmp="${DIR}/.library.xml.new"
    rm -f "${tmp}"
    if (( ${#zims[@]} )); then
        echo "adding the ${#zims[@]} ZIM file(s) already in ${DIR}"
        kiwix-manage "${tmp}" add "${zims[@]}" || die "kiwix-manage could not read the ZIM files in ${DIR}"
    else
        echo '<library version="20110515"></library>' >"${tmp}"
    fi
    chmod 0644 "${tmp}"
    mv "${tmp}" "${LIBRARY}"
}

setup_service() {
    cat >"${UNIT_FILE}" <<UNIT
[Unit]
Description=Kiwix offline content server (pimon catalogue)
Wants=network-online.target
After=network-online.target local-fs.target
RequiresMountsFor=${DIR}

[Service]
User=kiwix
# --monitorLibrary picks up a rebuilt library file within a second or two, so
# a finished download shows up without a restart.
ExecStart=/usr/bin/kiwix-serve --library --port=${PORT} --monitorLibrary --nodatealiases ${LIBRARY}
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --quiet kiwix-serve.service
    systemctl restart kiwix-serve.service
}

check_service() {
    local i
    for (( i = 0; i < 20; i++ )); do
        # stderr first, in a subshell: bash reports a refused connection
        # itself, before a later 2>/dev/null on the same line applies.
        if (exec 2>/dev/null 3<>"/dev/tcp/127.0.0.1/${PORT}"); then
            echo "Kiwix is at http://$(hostname -I | awk '{print $1}'):${PORT}/ serving ${DIR}"
            return
        fi
        sleep 1
    done
    journalctl -u kiwix-serve.service -n 30 --no-pager || true
    die "kiwix-serve is not answering on port ${PORT}"
}

check_dir
setup_user
setup_library
setup_service
check_service
