# DVM FNE Live Activity Monitor

A small, read-only web page showing live activity on a [DVMProject](https://github.com/DVMProject/dvmhost)
FNE: who is talking now, recently heard calls with duration and BER, rejected key-ups, and when each site was
last heard. The page updates by itself.

It follows the `dvmfne` system journal and keeps its own call history in SQLite. It never connects to
or changes the FNE. This is an independent hobby project, not part of DVMProject.

## Requirements

- Linux with systemd 247 or newer (developed on Debian 12)
- Python 3, standard library only
- `dvmfne` running as a systemd service on the same machine

The monitor depends on these `dvmfne` settings:

| Setting | Needed value | Why |
| --- | --- | --- |
| `useSyslog` | `true` | puts the FNE log in the journal |
| `allowActivityTransfer` | `true` | accepts call activity from the hosts |
| `logActivityToLog` | `true` | writes that activity to the log. **It is off by default, and no calls appear without it.** |
| `allowDiagnosticTransfer` | `true` | accepts the detailed BER lines (optional) |

Each `dvmhost` also needs `allowActivityTransfer: true`, and `allowDiagnosticTransfer: true` for detailed BER.

## Install

As root:

```sh
git clone https://github.com/tsawyer/fne-monitor.git /opt/fne-monitor
cd /opt/fne-monitor
useradd --system --no-create-home --shell /usr/sbin/nologin fnemon
cp settings.example.json settings.json
cp fne-monitor.example.service /etc/systemd/system/fne-monitor.service
```

Edit `settings.json`, then start it:

```sh
systemctl daemon-reload
systemctl enable --now fne-monitor
curl http://127.0.0.1:8090/api/state
```

## Updating

As root:

```sh
cd /opt/fne-monitor && git pull && systemctl restart fne-monitor
```

Your `settings.json` and call history are left alone. If `fne-monitor.example.service` changed, copy it to
`/etc/systemd/system/fne-monitor.service` again and run `systemctl daemon-reload` before restarting.

## Settings

`settings.json` is ignored by git. Every setting is optional. Restart the service after a change.

| Setting | Meaning | Default |
| --- | --- | --- |
| `title` | name in the page header and browser tab | `DVM FNE` |
| `logo` | full path of a square image for the header and the browser tab, bookmark and home screen icon | none |
| `links` | header links, each with `text` and `url` | none |
| `db` | call history database | `monitor.db` in the working directory |
| `names` | JSON file of radio ID to callsign | none |
| `first_names` | JSON file of radio ID to first name | none |
| `unit` | systemd unit of the FNE | `dvmfne` |
| `backfill` | how far back to read on the first run, as a `journalctl --since` value | `-3d` |
| `keep_days` | days of history to keep | `90` |
| `listen`, `port` | address and port to serve on | `127.0.0.1`, `8090` |
| `ber_sites` | peer IDs whose BER is always shown | none |
| `talkgroups` | talkgroup number to name | none |
| `sites` | peer ID to a site `name` and `site_id` | none |

BER shows `n/a` for a site until it reports a nonzero value. List a peer in `ber_sites` only if you know its
BER is reliable; see [Known limitation](#known-limitation).

The name files are plain JSON, and are reread when they change:

```json
{"1234567": "N0CALL"}
```

`db`, `names`, `first_names`, `unit`, `backfill`, `keep_days`, `listen` and `port` can also be given on the
command line, which overrides the file. See `python3 monitor.py --help`.

## Known limitation

**BER may show `n/a` for V.24/DFSI hosts on `dvmhost` R06.** Error counts from these hosts aren't reported
correctly in R06A00. This is fixed in the `r06a02_dev` branch
([DVMProject/dvmhost#155](https://github.com/DVMProject/dvmhost/pull/155)). Once a host has the fix, its BER
appears by itself after the first call with errors.

Don't add a host without the fix to `ber_sites`, or its calls will always show 0.00%. Hosts using an
over-the-air modem count errors differently and should not be affected.

## Putting it on the web

The monitor has no login or HTTPS, so keep it on `127.0.0.1` behind a web server. Any web server that can proxy
will do. This example uses nginx, and the standard Debian package is all you need:

```sh
sudo apt install nginx
```

The two `location` blocks go inside a `server` block. On a new Debian install that is in
`/etc/nginx/sites-available/default`; if you already have a site, add them to its file.

```nginx
server {
    listen 80;
    server_name fne.example.com;

    location = /live { return 301 /live/; }
    location /live/ {
        proxy_pass http://127.0.0.1:8090/;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
    }
}
```

Keep the slash at the end of the `proxy_pass` line, or the monitor answers "not found". `proxy_buffering off`
lets live updates through without delay.

Check the configuration and load it:

```sh
sudo nginx -t && sudo systemctl reload nginx
```

The page is then at `http://fne.example.com/live/`. If you use a firewall, open port 80, and 443 for HTTPS. Leave
8090 closed.

For HTTPS, point a domain name at the server, then let certbot get a certificate and update the nginx site:

```sh
sudo apt install certbot python3-certbot-nginx
sudo certbot --nginx -d fne.example.com
```

Anyone who can open the page can see radio IDs, callsigns, names, talkgroups, sites and peer IDs. To limit who can
see it, add a password with nginx's `auth_basic`.

## Tests

```sh
python3 test_monitor.py
```

## License

[MIT](LICENSE)
