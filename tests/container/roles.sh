#!/bin/bash
# Every system role, applied twice, in a container of the recorded CachyOS image that systemd
# runs (tests/test_roles_container.py starts it with the checkout read-only at /src and runs
# this as root). It makes what an installed CachyOS already has: a FAT /boot with Limine, a
# Btrfs /home, a kernel, SDDM, NetworkManager, an active firewall and a machine signed in to a
# Tailnet. Then the wrapper applies the whole site.yml twice with every setting a role reads,
# and twice without them. Snapper is the fake one, as in system.sh; the other stand-ins
# are below, each with its reason. SHAFFY_CONTAINER_PACKAGES=all installs every public package and
# builds the real AUR recipes; otherwise the largest are omitted and a probe stands in.
set -euo pipefail
umask 022 # systemd starts a container without one
packages=${SHAFFY_CONTAINER_PACKAGES:-small}
# Large, and no role needs more of them than their installation, which pacman does alike for all.
omitted=(chatgpt-desktop-bin chromium claude-desktop reaper spotify-launcher texlive-langeuropean texlive-meta
  wine-staging yabridgectl zettlr zotero)
recipes=(docker-rootless-extras ttf-ms-fonts) # every AUR recipe of defaults/packages/

pacman -Syu --needed --noconfirm mise uv chezmoi python-yaml python-jsonschema snapper git base-devel \
  bubblewrap xdg-user-dirs sudo wayland libxkbcommon btrfs-progs dosfstools >/dev/null

# The machine's own file systems. A loop device needs a Docker that runs as root, and a node here,
# where no udev makes one for the device the kernel hands out.
for number in {0..31}; do
  [[ -e /dev/loop${number} ]] || mknod "/dev/loop${number}" b 7 "${number}" 2>/dev/null || break
done
mounted() { [[ $(findmnt -no FSTYPE "$1") == "$2" ]]; }
if ! mounted /home btrfs; then
  truncate -s 20G /var/home.img && mkfs.btrfs -q /var/home.img && mount -o loop /var/home.img /home
fi
if ! mounted /boot vfat; then
  truncate -s 1G /var/boot.img && mkfs.vfat -F 32 /var/boot.img >/dev/null && mount -o loop /var/boot.img /boot
fi

# What CachyOS's Niri installation brings.
mkdir -p /etc/default /boot/EFI/limine
echo 'KERNEL_CMDLINE[default]="quiet splash root=/dev/mapper/root"' >/etc/default/limine
pacman -S --needed --noconfirm gnome-keyring limine limine-mkinitcpio-hook linux-cachyos-lts networkmanager niri \
  plymouth sddm tailscale ufw upower xdg-utils headscale >/dev/null
cp /usr/share/limine/BOOTX64.EFI /boot/EFI/limine/limine_x64.efi
sed -i 's/^HOOKS=(base systemd /&plymouth /' /etc/mkinitcpio.conf
echo 'quiet splash root=/dev/mapper/root' >/run/cmdline
mount --bind /run/cmdline /proc/cmdline
ufw --force enable >/dev/null

# Docker mounts its own resolver file over this one, which the tailnet role links instead.
servers=$(awk '$1 == "nameserver" {print $2}' /etc/resolv.conf | tr '\n' ' ')
umount /etc/resolv.conf
echo "nameserver ${servers%% *}" >/etc/resolv.conf
mkdir -p /etc/systemd/resolved.conf.d
printf '[Resolve]\nDNS=%s\n' "${servers}" >/etc/systemd/resolved.conf.d/container.conf
systemctl restart systemd-resolved
systemctl start NetworkManager upower

# A Tailnet of one: Headscale beside the client, which sends no logs, and no relay outside.
cat >/etc/headscale/config.yaml <<'EOF'
server_url: http://127.0.0.1:8080
listen_addr: 127.0.0.1:8080
disable_check_updates: true
noise: {private_key_path: /var/lib/headscale/noise_private.key}
prefixes: {v4: 198.51.100.0/24}
derp:
  urls: []
  server:
    enabled: true
    region_id: 999
    stun_listen_addr: 127.0.0.1:3478
    private_key_path: /var/lib/headscale/derp_server_private.key
    automatically_add_embedded_derp_region: true
database: {type: sqlite, sqlite: {path: /var/lib/headscale/db.sqlite}}
dns: {magic_dns: false, override_local_dns: false, base_domain: tailnet.invalid}
unix_socket: /run/headscale/headscale.sock
EOF
mkdir -p /etc/systemd/system/tailscaled.service.d
printf '[Service]\nEnvironment=TS_NO_LOGS_NO_SUPPORT=true\n' >/etc/systemd/system/tailscaled.service.d/container.conf
mkdir -p /etc/systemd/system/fwupd-refresh.timer.d # it never starts in a container otherwise
printf '[Unit]\nConditionVirtualization=\n' >/etc/systemd/system/fwupd-refresh.timer.d/container.conf
systemctl daemon-reload
systemctl start headscale tailscaled
timeout 30 bash -c 'until headscale users list >/dev/null 2>&1; do sleep 0.5; done'
headscale users create tester >/dev/null
key=$(headscale preauthkeys create --user 1 --output json | python3 -c 'import json, sys; print(json.load(sys.stdin)["key"])')
tailscale up --login-server http://127.0.0.1:8080 --auth-key "${key}" --timeout 60s

useradd --create-home tester
printf '%s\n' 'tester ALL=(ALL) NOPASSWD: ALL' 'Defaults env_keep += "SHAFFY_AUR_URL"' >/etc/sudoers.d/shaffy-test
cp -a /src /home/tester/checkout
rm -rf /home/tester/checkout/collections /home/tester/checkout/artifacts
supplement=/home/tester/supplement
cp -a /src/tests/fixtures/supplements/roles "${supplement}"

# Another program holds the associations that the browser role takes, as ChatGPT does where it is
# installed. xdg-mime passes over an entry whose program it cannot find as a file.
printf '[Desktop Entry]\nType=Application\nName=Other\nExec=sleep\n' >/usr/share/applications/other.desktop
mkdir -p /home/tester/.config
printf '%s\n' '[Default Applications]' x-scheme-handler/http=other.desktop text/csv=other.desktop \
  >/home/tester/.config/mimeapps.list
mkdir -p /home/tester/.local/share/keyrings
echo login >/home/tester/.local/share/keyrings/default

# Stand-ins. This container's / is no disk, and login asks which device is mounted there and
# whether an encrypted one is beneath it; a container never hibernates, and power asks logind
# whether the machine can; and the devices in /sys are the host's, not for udev to trigger.
rm /etc/mtab
sed 's|^overlay / overlay|/dev/mapper/root / btrfs|' /proc/self/mounts >/etc/mtab
echo 'f /etc/mtab' >/etc/tmpfiles.d/00-container.conf # before the line that links it to /proc
cat >/usr/local/bin/lsblk <<'EOF'
#!/bin/bash
[[ $* == '--noheadings --inverse --output TYPE /dev/mapper/root' ]] && printf 'crypt\npart\ndisk\n' && exit
exec /usr/bin/lsblk "$@"
EOF
cat >/usr/local/bin/busctl <<'EOF'
#!/bin/bash
[[ ${!#} == CanHibernate ]] && echo '{"type":"s","data":["yes"]}' && exit
exec /usr/bin/busctl "$@"
EOF
cat >/usr/local/bin/udevadm <<'EOF'
#!/bin/bash
[[ $1 == trigger ]] && exit
exec /usr/bin/udevadm "$@"
EOF
chmod 0755 /usr/local/bin/{lsblk,busctl,udevadm}

aur=
if [[ ${packages} == all ]]; then
  omit=
else
  omit=$(printf '%s, ' "${omitted[@]}")
  aur=file:///home/tester/aur
  for name in "${recipes[@]}"; do
    mkdir -p "/home/tester/aur/${name}.git"
    sed "s/shaffy-probe/${name}/g" /src/tests/fixtures/packages/shaffy-probe/PKGBUILD \
      >"/home/tester/aur/${name}.git/PKGBUILD"
  done
fi
settings() { # settings of the supplement, one package to add or remove, and those this run leaves out
  cat "$1"
  echo "packages: {$2: [htop], omit: [${omit%, }]}"
}
settings /src/tests/fixtures/supplements/roles/config.yaml extra >"${supplement}/config.yaml"
chown -R tester: /home/tester

run() { # run a command as the target user in the checkout
  runuser -u tester -- env -i HOME=/home/tester USER=tester PATH=/usr/local/bin:/usr/bin LANG=C.UTF-8 \
    SHAFFY_TEST_PREREQUISITES=fake SHAFFY_TEST_ROOT_STATE=/var/lib/shaffy ${aur:+SHAFFY_AUR_URL=${aur}} \
    bash -c 'cd /home/tester/checkout && exec "$@"' bash "$@"
}
if [[ -n ${aur} ]]; then
  for name in "${recipes[@]}"; do
    recipe=(git -C "/home/tester/aur/${name}.git")
    run "${recipe[@]}" init -q
    run "${recipe[@]}" add PKGBUILD
    run "${recipe[@]}" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false commit -q -m probe
  done
fi
run mise trust mise.toml >/dev/null
run mise install ansible-core >/dev/null
run mise exec ansible-core -- ansible-galaxy collection install -r requirements.yml -p collections >/dev/null
run ./bin/shaffy supplement attach --supplement "${supplement}" >/dev/null

apply() { # the whole site.yml; the test reads each task's outcome between these lines
  echo "APPLY $1"
  run ./bin/shaffy apply --system 2>&1
  echo "APPLIED $1"
}
apply first
apply second
printf '%s\n' 'schema_version: 1' 'supplement_id: synthetic-roles' 'desktop: {boot_splash: false}' >/run/without.yaml
settings /run/without.yaml remove >"${supplement}/config.yaml"
apply without-first
apply without-second
