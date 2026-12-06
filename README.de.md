# AIdashy

🇬🇧 [English](README.md) · 🇩🇪 Deutsch

Ein konfigurierbares Dashboard für mehrere KI-Modelle. Zum Start sind Strata, Project Maya und Basalt enthalten.

Telemetrie für mehrere LLM-Server (Maya / Basalt / Strata) im LAN: Auslastung, VRAM, Leistung,
Durchsatz, letzte Requests, Miner-Steuerung. Ein Python-Prozess ohne Abhängigkeiten (nur Standardbibliothek).

V2 ergänzt das, was V1 nicht konnte, weil die Sammlung nur lief, während ein Browser offen war:
ein Background-Sampler, der Verlauf in SQLite schreibt, Health-States mit Gründen, Alerts bei
Übergang und Perzentil-Metriken statt Momentwerten.

<p align="center">
  <img src="docs/screenshot-desktop.png" alt="AIdashy – Desktop-Ansicht" width="80%">
</p>

<p align="center">
  <img src="docs/screenshot-mobile.png" alt="AIdashy – Handy-Ansicht" width="26%">
  <img src="docs/screenshot-config-mobile.png" alt="AIdashy – Konfiguration auf dem Handy" width="26%">
</p>

<p align="center">
  <img src="docs/screenshot-config.png" alt="AIdashy – Konfigurationsseite" width="80%">
</p>

<p align="center">
  <img src="docs/screenshot-benchmark.png" alt="AIdashy – Benchmark-Seite" width="40%">
</p>

Aufnahmen von einer laufenden Instanz im LAN (3 Rechner, 4 GPUs). Die Health-Badges zeigen
`ok`/`stuck` mit Grund; `no value (the engine does not report it)` ist das, was das Dashboard zeigt, wenn
eine Engine für ein Feld nichts meldet — es füllt eine Lücke nie mit einer Schätzung. Die Benchmark-Seite
ist hier leer, weil noch kein Lauf ausgeführt wurde: Benchmark-Werte werden getrennt von der Live-Telemetrie
gespeichert und erscheinen erst nach einem Lauf gegen eine idle Engine.

## Neues System einrichten

```bash
git clone https://github.com/JDmotions/AIDashyV2.git <DASHBOARD_DIR> && cd <DASHBOARD_DIR>
python3 server.py            # <DASHBOARD_DIR> = beliebiger Ordner; legt config.json aus config.default.json an, läuft auf :8095
```

Dann im Browser `http://<rechner>:8095/config` öffnen und eintragen:

- **Rechner** (IP, Name, Rolle) – Engines werden per Port-Scan (`scan_ports`) automatisch gefunden. Optional
  **Bezeichnungen** pro Rechner für GPU, CPU und RAM: Jeder Graph wird mit seiner Ressource beschriftet (VRAM und
  GPU-Leistung mit „2× RTX 3090“, CPU mit „i9-9900K“, RAM mit „128 GB“) statt mit dem Rechnernamen, der im Tooltip
  bleibt. Leere Felder werden aus der gemeldeten Hardware abgeleitet (Herstellerwörter weg, gleiche Karten gezählt,
  RAM auf die verbaute Modulgröße gerundet); das Feld zeigt den abgeleiteten Wert als Platzhalter. Eine Bezeichnung
  ist immer nur eine Ressource; teilen sich Rechner eine („96 GB“ zweimal), steht ein kleines graues Kürzel daneben –
  die Modellnummer einer abweichenden Ressource („5090“), sonst ein kurzer Name oder eine Nummer.
- **API-Keys** bzw. Key-Dateien der Engines
- **Engines** (Name, Farbe, UI-Pfad je Diensttyp)

Alternativ eine exportierte Konfiguration über **⇧ Import** laden.

### Als Dienst (systemd, Benutzer)

```bash
mkdir -p ~/.config/systemd/user
for f in deploy/*.service; do sed "s#<DASHBOARD_DIR>#$PWD#g" "$f" > ~/.config/systemd/user/$(basename "$f"); done
systemctl --user daemon-reload
systemctl --user enable --now cluster-dashboard.service
loginctl enable-linger $USER          # läuft auch ohne Anmeldung
```

### Zugriff von außen (optional)

1. Login anlegen: `python3 server.py --set-password BENUTZER`, Dienst neu starten
2. `cloudflared` nach `bin/` legen ([Releases](https://github.com/cloudflare/cloudflared/releases))
3. `systemctl --user enable --now cluster-dashboard-tunnel.service` – die URL steht in `tunnel.url`
4. Optional Mail bei neuer URL: `tunnel.env` mit `MAIL_CMD=sendmail` und `MAIL_PREFIX="…"` anlegen

Im LAN ist kein Login nötig, über den Tunnel immer.

## Andere Engines

Neben den eigenen Engines (Maya, Basalt, Strata) erkennt das Dashboard beim Port-Scan diese
Engines selbst und zeigt sie als eigene Karte (`engines.py`):

| Engine | Erkennung | Was angezeigt wird | Voraussetzung |
|---|---|---|---|
| llama.cpp (`llama-server`) | `/props` | Modell, Kontext, Slots, laufende/wartende Requests, Prefill/Decode tok/s, Token-Summen | Raten und Summen nur mit `--metrics` |
| vLLM | `/metrics` (`vllm:`) | laufend/wartend, KV-Cache %, Prefix-Cache-Treffer, TTFT Ø, tok/s, Token- und Request-Summen | – |
| SGLang | `/get_server_info` | laufend/wartend, KV-Auslastung, Cache-Treffer, tok/s, TTFT | Metriken nur mit `--enable-metrics` |
| Hugging Face TGI | `/info` | Batch/Queue, tok/s, Token-Summen, Ø Zeit pro Token | – |
| TabbyAPI (ExLlama) | `/.well-known/serviceinfo` | wie llama.cpp, plus gecachte Prompt-Tokens | `/metrics` mit `network.enable_metrics: true`; API-Key in der Konfiguration |
| Ollama | `/api/version` + `/api/tags` | geladene Modelle, Kontext, Quantisierung, VRAM | `OLLAMA_HOST=0.0.0.0` (sonst nur localhost); keine Durchsatzwerte |
| LM Studio | `/api/v0/models` | geladenes Modell, Kontext, Quantisierung | Server „im lokalen Netz bereitstellen“; keine Durchsatzwerte |
| KoboldCpp | `/api/extra/version` | Modell, Kontext, letzter Decode tok/s, Anzahl Generierungen | – |
| NVIDIA Triton | `/v2` | Requests, Warteschlange, GPU-Werte (Metrik-Port 8002) | – |
| Aphrodite | `/metrics` (`aphrodite:`) | wie vLLM | – |
| jede OpenAI-API | `/v1/models` mit Modellen | Modellliste | – |

Welche Engines gesucht werden, steht im eigenen Konfig-Schritt **Andere Engines (Erkennung)**
unter `/config`: pro Engine ein Haken und die Ports (mit den Standard-Ports vorbelegt). Abgesucht
werden `scan_ports` (eigene Engines) plus die Ports der angehakten Engines; ist nichts angehakt,
sucht das Dashboard nur die eigenen Engines. In `config.json` steht das unter `engines`.

- Ports, die antworten, aber keine Engine sind, werden 10 Minuten lang nicht erneut abgefragt.
- Gateways/Proxys (`/health` mit `backends` oder `service` „gateway/proxy/router“) und
  OpenAI-Zugänge, deren Modell schon eine erkannte Engine anbietet, bekommen keine eigene Karte.
- Die Suche läuft im Hintergrund und hält die Anzeige nicht auf.

Die Tabelle beruht auf der Dokumentation der Engines. Echt getestet sind llama.cpp (`llama-server`)
und LM Studio; die übrigen gegen nachgestellte Antworten im dokumentierten Format.
Ollama und LM Studio haben keine Zähler – Durchsatz ließe sich dort nur über einen Proxy messen.

### GPU-Werte für fremde Engines

Fremde Engines melden keine Hardware. Das Dashboard übernimmt die Werte vom eigenen Engine-Server
auf demselben Rechner (Hinweis „Hardware: Maya“ auf der Karte). Läuft dort keiner, liefert sie der
GPU-Agent `bin/gpu-agent.py` (eine Datei, nur Standardbibliothek, braucht `nvidia-smi`):

```bash
python3 bin/gpu-agent.py --port 9835          # Linux und Windows
sed "s#<DASHBOARD_DIR>#$PWD#g" deploy/gpu-agent.service > ~/.config/systemd/user/gpu-agent.service
systemctl --user daemon-reload && systemctl --user enable --now gpu-agent.service
```

Das Dashboard fragt ihn automatisch auf Port 9835 ab (`gpu_agent_port` in `config.json`).
Unter Windows z. B. per geplanter Aufgabe `pythonw gpu-agent.py` bei der Anmeldung starten.

## Verlauf und Background-Sampler

V1 hat nur gesammelt, während ein Browser offen war — nichts blieb nach einem Reload erhalten, und ein
Benchmark war nicht möglich. V2 sammelt im `poll_s`-Intervall in einem eigenen Thread, ob jemand schaut
oder nicht, und schreibt jede Probe in SQLite (`history.db`, neben `config.json`).

- **Tabellen**: `samples` (eine Zeile pro Runde und Metrik) plus `rollups` pro Minute/Stunde/Tag. Das
  schmale Format ist bewusst: Ein Node meldet nur die Metriken, die er hat — ein breites Schema bräuchte
  eine NULL-Spalte pro Metrik und eine Migration für jeden neuen Key.
- **Retention** läuft beim Schreiben (alle `check_writes` Schreibvorgänge), nie als Cron: Rohproben
  bleiben 24 h, Rollups 30 d. Beides im `history`-Block von `config.json`.
- **Range switch** `1 h | 24 Std | 7 Tage | 30 Tage` über `GET /api/history?node=<id>&range=…`, maximal
  500 Punkte pro Node; die feinste Ebene, die in die Grenze passt, wird automatisch gewählt. Eine
  unbekannte Range fällt auf 1 h zurück statt zu fehlerisieren, damit ein alter Link funktioniert.
- **Kostenkontrolle**: Ein Host, der `SKIP_AFTER` Runden in Folge nicht antwortet, wird bis zum nächsten
  `rediscover_s`-Fenster übersprungen. Eine Runde, in der er antwortet, setzt den Zähler zurück. Der Cache
  ist bewusst die letzte bekannte Wahrheit — die Gate ist eine Kostenentscheidung der Sampler-Runde, kein
  Merkmal der Daten.

## Perzentile, context utilisation, throttle reasons

Momentwerte sind für eine Latenzaussage nicht brauchbar, deshalb rechnet V2 aus gespeicherten Proben:

- **TTFT p95** pro Node über die gewählte Range, nearest rank, nur Standardbibliothek. Braucht mindestens
  `P95_MIN_N` Proben (Standard 20); darunter bleibt das Feld None mit einem i18n-Grund, damit die UI
  "nicht genug Daten" sagen kann statt eine Einzelwert-Zahl zu zeigen. p95 wird pro Range gerechnet, nicht
  global. Die Rollup-Tabelle trägt eine nullable `p95`-Spalte — n/avg/vmin/vmax können keine Percentile
  tragen, weil ein Percentile die Werte braucht, nicht eine laufende Aggregation.
- **Context utilisation** als Prozent, geklemmt auf [0, 100] nach derselben Regel wie `kv_usage`. Wenn die
  Engine nichts meldet, bleibt das Feld None und wird nicht geschätzt.
- **GPU throttle reasons** als kurze maschinenlesbare Codes: `hw`, `sw_power_cap`, `thermal`, `memory`,
  `none`. Gelesen aus den Metric-Feldern, wo sie vorhanden sind; kein Shell, kein nvidia-smi-Aufruf.

## Health-States und Alerts

States kommen aus dem Trailing-Fenster (120 s), nie aus einer Einzelprobe, mit Mindestanzahl **und**
Mindestspan für jeden non-ok State — sonst flippt eine einzelne fehlgeschlagene Runde die Anzeige. Regeln
in `health.py`:

| State | Regel |
|---|---|
| `offline` | keine Antwort in `OFFLINE_N` Proben mit Span |
| `degraded` | außerhalb des Bereichs oder nicht-endlicher Wert in `BAD_N` Proben mit Span; oder Engine antwortet, aber die Metriken fehlen `METRICS_GAP_N` Runden in Folge |
| `stuck` | Rate null, während ein Request in Arbeit ist, länger als `STUCK_AFTER_S` |
| `ok` | nichts davon |

Miner werden nur gemeldet, von diesem Paket nie gesteuert (`miner.stuck`).

`alerts.py` feuert beim **Übergang** in `stuck` oder `offline`, nicht auf einen stabilen Zustand: ein Alert
pro Episode, Debounce-Fenster (Standard 120 s) und Mindest-Dwell (5–30 s). Die erste Beobachtung eines
Objekts setzt nur den Baseline-Wert und alarmiert nie — ein Node, der beim Start schon offline ist,
alarmiert nicht. Recovery alarmiert nicht. Lieferung ist auf beiden Wegen optional: `alert_webhook_url`
(http/https, urllib POST, 5 s Timeout) oder `alert_command` (absoluter ausführbarer Pfad, als Argumentliste
aufgerufen, nie ein Shell). Ohne Hook wird der Alert nur protokolliert. Lieferung läuft im Daemon-Thread,
damit `/api/all` nicht verzögert wird.

Health-Auswertung läuft, wenn `/api/all` abgefragt wird: ohne pollenden Client entstehen keine Alerts.

## Sicherheit (V2)

- **Host-Allow-List** (`allowed_hosts` in `config.json`) gegen DNS-Rebinding: ein fremder Host-Header gibt
  421. Leer bedeutet wie bisher alle Hosts.
- **Origin-Prüfung auf GET und POST**: fetch/XHR senden einen Origin, ein Formular-GET nicht — deshalb sitzt
  die Prüfung auf beiden Routen, und ohne Origin bleibt es akzeptiert.
- gzip nur, wenn der Client es verlangt (`q > 0`); `q=0` wird respektiert.
- Fehlerlog rotiert bei 1 MB mit Lock; Testläufe mit `--config` schreiben in den eigenen Ordner, nicht ins
  Repo.
- **IPs verstecken** maskiert jede Adresse auf der Seite – Kartenzeilen, Miner- und Health-Gründe, Gate- und
  Benchmark-Fehler – und den Wallet-Wert; serverseitige Screenshots maskieren die Wallet immer.

## Sprachen

Oberfläche, Konfiguration, Login und Server-Meldungen sind übersetzt (Deutsch, Englisch).
Umschalter `🌐` oben; die Wahl wird im Browser gespeichert, `?lang=en` erzwingt eine Sprache.
Ohne Wahl gilt die Browsersprache, sonst Englisch.

Texte liegen in `i18n/<code>.json` (flach, `"schluessel": "Text mit {platzhalter}"`).
Neue Sprache: `i18n/en.json` kopieren, z. B. nach `i18n/fr.json`, `_meta.name`/`_meta.locale`
anpassen und übersetzen – sie erscheint automatisch im Umschalter. Fehlende Schlüssel fallen auf Englisch zurück.

## Konfiguration exportieren

Unter `/config`:

| Button | Inhalt |
|---|---|
| ⇩ Export | alles außer API-Keys und Login – zum Weitergeben oder als Vorlage |
| ⇩ Export + Geheimnisse | vollständig inkl. Keys und Passwort-Hash – nur im LAN, wie ein Passwort behandeln |
| ⇧ Import | übernimmt eine Export-Datei; fehlende Keys bleiben erhalten, der Login wird nie überschrieben, Miner-Befehle nur aus dem LAN |

SSH-Schlüssel (`keys/`) sind in keinem Export enthalten und müssen separat kopiert werden.

## Wallet-Kontostand (optional)

Auf der Config-Seite kannst du unter **Wallet** deine Miner-Adresse eintragen. Das Dashboard zeigt dann ein Feld
mit der Summe deiner Coins und ihrem aktuellen Wert: in EUR bei deutscher Oberfläche, in USD bei englischer. Die
Summe ist der Wallet-Bestand auf der Chain (aus einem Block-Explorer) plus das, was der Pool noch schuldet; der
Tooltip schlüsselt sie auf und zeigt, was bisher ausgezahlt wurde, den Kurs und wie alt die Daten sind.
Voreingestellt sind HeroMiners (`https://pearl.herominers.com/api`, Endpunkte `stats` und `stats_address`), die
Explorer-API von pearlchain.live (`https://pearlchain.live/api/explorer`, Bestand in Basiseinheiten zu 1e8, gegen den
offiziellen Explorer geprüft) und die CoinGecko-Coin-ID `pearl-2`; alle drei lassen sich ändern, eine leere
Explorer-API schaltet die Chain-Quelle ab.

- Die Adresse geht nur an den Pool und den Explorer. CoinGecko bekommt die Coin-ID, sonst nichts.
- Fehlt ein Teil der Summe, wird keine Summe angezeigt (eine kleinere Summe darf nicht vollständig aussehen).
- Beide Quellen werden im Hintergrund alle 5 Minuten abgefragt; eine langsame Quelle verzögert die Seite nie.
- Antwortet eine Quelle nicht, steht „–“ mit dem Grund da, nie ein geschätzter Wert. Der letzte gute Wert bleibt
  mit seinem eigenen Zeitstempel erhalten.
- Die Adresse steht nie in `/api/all` (nur maskiert, bei „IPs verbergen“ gar nicht), und im Demo-Modus ist das
  Feld ausgeblendet.

## GPU-Modi (optional)

Manche Rechner belegen dieselben GPUs wahlweise mit verschiedenen Modellen – zum Beispiel ein Crosscheck-Modell
**oder** zwei Instanzen eines anderen Modells hinter einem Load Balancer. Beides braucht alle Karten, also läuft
immer nur eines. Mit GPU-Modi zeigt das Dashboard über den Karten die Leiste „GPU-Belegung“ mit dem aktiven Modus
und einem Knopf pro Modus.

Eingerichtet wird das auf der Config-Seite unter **GPU-Modi**, pro Rechner:

| Feld | Bedeutung |
|---|---|
| Rechner | Host oder IP, wie in der Rechnerliste |
| Status-Befehl | gibt eine Zeile wie `modus=<ID>` (oder `modus=off`) aus; läuft alle paar Sekunden, muss schnell sein |
| Status-Muster | optionaler regulärer Ausdruck mit einer Klammergruppe, Standard `modus=(\S+)` |
| SSH | optional Benutzer und Schlüssel (Pfad relativ zum Dashboard-Ordner): die Befehle laufen dann auf diesem Rechner; leer = auf dem Dashboard-Rechner als Dashboard-Benutzer |
| Modi | mindestens zwei: ID (`a-z 0-9 - _`), Bezeichnung, Umschalt-Befehl |
| Entladen-Befehl | optional: stoppt alles und gibt die GPUs frei (z. B. um den PC anders zu nutzen); bringt den Knopf „Entladen“, dann reicht auch ein einziger Modus |

Der Umschalt-Befehl soll die andere Seite stoppen, die eigene starten und erst zurückkehren, wenn sie bereit ist
(höchstens 25 min); sein Exit-Code entscheidet über Erfolg. Befehle werden als eine Zeile geschrieben, wie eine
Shell-Zeile zerlegt und **ohne Shell** ausgeführt. Ändern lassen sie sich nur aus dem LAN: Über den Tunnel ist der
Abschnitt nur lesbar und zeigt keine Befehle, ein Import über den Tunnel lässt ihn aus. Jede Umschaltung steht in
`mode-actions.log`.

## Miner-Steuerung (optional)

Das Dashboard kann pro Rechner einen GPU-Miner anzeigen (Hashrate, Shares, Temperatur) und per
Schalter starten/stoppen. Vorgesehen ist SRBMiner-MULTI mit eingeschalteter API
(`--api-enable --api-port 21550`); andere Miner funktionieren, solange sich Start, Stopp und Status
per Befehl abbilden lassen.

Die Miner stehen im Abschnitt `miners` der `config.json` (nicht über die Weboberfläche, weil
die Einträge Befehle ausführen). Schlüssel ist die IP aus `machines`.

Alles Miner-Bezogene (Miner-Box, Kachel „Miner aktiv“, Gate-Abschnitt auf der Konfigurationsseite) bleibt
ausgeblendet, bis ein konfigurierter Miner **erkannt** wurde – er hat seit dem Start mindestens einmal einen
verwertbaren Zustand geliefert (läuft, aus, pausiert oder startet). Die Erkennung bleibt bestehen, damit ein
einzelner SSH-Aussetzer die Bedienung nicht verschwinden lässt; ein Rechner ohne Miner zeigt nichts davon.

Platzhalter in den Beispielen – durch die eigenen Ordner ersetzen:

| Platzhalter | Bedeutung |
|---|---|
| `<MINER_DIR>` | Ordner des Miners (dort liegt `SRBMiner-MULTI` bzw. `SRBMiner-MULTI.exe`) |
| `<STATE_DIR>` | Ordner für Pausen-Datei, Zähler und Log des Watchdogs (Windows Standard `C:\ProgramData\miner`, Linux `/run`) |
| `<DASHBOARD_DIR>` | Ordner, in den AIdashy geklont wurde |

### Linux-Rechner, auf dem das Dashboard läuft (`kind: systemd`)

```json
"miners": {
  "192.168.0.10": { "kind": "systemd", "unit": "miner.service", "api": "http://127.0.0.1:21550/" }
}
```

1. Miner als systemd-Unit einrichten: Vorlage `deploy/miner/linux/miner.service.example`.
   Als normaler Benutzer (`User=`) laufen lassen – dann kann ein Proxy wie miner-gate ihn per
   SIGSTOP pausieren, und das Dashboard zeigt „pausiert“.
2. Dashboard-Benutzer darf genau diese Unit schalten: `deploy/miner/linux/sudoers.example`
   nach `/etc/sudoers.d/` (mit `visudo -f`). Das Dashboard ruft `sudo -n /usr/bin/systemctl start|stop <unit>`.
3. Status kommt aus der Miner-API (`api`) und `systemctl is-active`.

### Entfernte Rechner per SSH (`kind: ssh`, Windows oder Linux)

```json
"miners": {
  "192.168.0.20": {
    "kind": "ssh", "user": "miner", "key": "keys/miner_ed25519",
    "start":  "del /q \"<STATE_DIR>\\paused.flag\" 2>nul & schtasks /run /tn MinerStart",
    "stop":   "type nul > \"<STATE_DIR>\\paused.flag\" & taskkill /im SRBMiner-MULTI.exe /f",
    "status": "tasklist /FI \"IMAGENAME eq SRBMiner-MULTI.exe\" /NH & curl.exe -s -m 3 http://127.0.0.1:21550/",
    "process": "SRBMiner-MULTI.exe"
  }
}
```

- **SSH-Zugang:** Schlüsselpaar erzeugen (`ssh-keygen -t ed25519 -f keys/miner_ed25519 -N ""`),
  den öffentlichen Teil auf dem Zielrechner eintragen. Windows: OpenSSH-Server aktivieren
  (Einstellungen → Optionale Features), Schlüssel in `C:\Users\<user>\.ssh\authorized_keys`, bei
  Administratoren stattdessen in `C:\ProgramData\ssh\administrators_authorized_keys`.
- **Befehle** laufen unter Windows in `cmd.exe`. `status` muss den Prozessnamen (`process`)
  ausgeben, wenn der Miner läuft; folgt danach JSON der Miner-API, zeigt das Dashboard Hashrate und Shares.
- **Start über eine geplante Aufgabe:** GPU-Miner müssen in der angemeldeten Benutzersitzung
  laufen, nicht in der SSH-Sitzung. Deshalb startet `start` eine Aufgabe (`schtasks /run`), die
  „nur ausführen, wenn der Benutzer angemeldet ist“ eingestellt ist. Anlegen mit
  `deploy/miner/windows/install-miner-tasks.ps1` (siehe unten).
- **Pausen-Datei:** `stop` legt `paused.flag` an, `start` löscht sie. Daran erkennt der Watchdog,
  dass der Miner absichtlich aus ist (Dashboard-Schalter oder miner-gate), und startet ihn nicht neu.

`"enabled": false` und `"note": "…"` blenden einen Miner aus bzw. zeigen einen Hinweis statt des Schalters.

### Miner-Gate (optional, standardmäßig aus)

Das Gate pausiert den Miner eines Rechners, solange eine Engine auf diesem Rechner arbeitet, und setzt ihn
nach einem durchgehenden Leerlauf-Fenster fort – die Inferenz bekommt die volle GPU, das Mining die Leerlaufzeit.

```json
"gate": { "enabled": true, "resume_after_s": 60, "pause_flag": "/run/miner.paused" }
```

- **Pause:** sobald eine Engine des Rechners einen Request in Arbeit hat (einmal pro Rechner und
  Sampler-Runde entschieden, über alle seine Engines).
- **Fortsetzen:** nach `resume_after_s` durchgehendem Leerlauf (10–3600 s); ein Request dazwischen startet das
  Fenster neu.
- **Wie pausiert wird**, hängt von der Art ab: `systemd`-Miner bekommen `SIGSTOP`/`SIGCONT` für den in
  `"process"` genannten Prozess (gleicher Benutzer wie das Dashboard, kein sudo; ohne Namen wird nichts geraten,
  das Gate meldet `no_name`); `ssh`-Miner führen ihre eigenen `"pause"`/`"resume"`-Befehle aus oder – wenn
  diese fehlen – ihre `stop`/`start`-Befehle, dann mit einem Fortsetz-Fenster von mindestens 300 s
  (Neustart-Aufwand, Watchdog-Sperre des Rigs).
- Das Gate setzt nur Miner fort, die es selbst pausiert hat, pausiert nie einen Miner, der nicht läuft, weicht
  dem Dashboard-Schalter (Start/Stopp von Hand lässt es den Rechner vergessen) und übergeht nie `pause_flag`.
- Welche Miner es pausiert hält, übersteht einen Neustart (`gate-state.json` neben der Config). Wird das Gate
  ausgeschaltet oder ein gehaltener Miner deaktiviert bzw. aus der Config entfernt, wird er fortgesetzt.
- Die Miner-Box zeigt den Gate-Zustand und die letzte fehlgeschlagene Aktion mit Grund.

Grenze: Ein Stopp direkt am Rig (außerhalb des Dashboards) ist nicht sichtbar; das Leerlauf-Fenster kann diesen
Miner wieder starten. Ein Request, der an allen vom Dashboard abgefragten Engines vorbeigeht, pausiert nichts.

### Watchdogs

Ein Watchdog startet den Miner neu, wenn er abstürzt oder hängt (Prozess läuft, aber API stumm
oder Hashrate 0). Er lässt den Miner in Ruhe, wenn er absichtlich gestoppt oder pausiert ist.

**Linux** (`deploy/miner/linux/`):

```bash
sudo install -m 755 miner-watchdog.sh /usr/local/sbin/
sudo cp miner-watchdog.service miner-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now miner-watchdog.timer
journalctl -t miner-watchdog          # was er getan hat
```

- Abstürze fängt schon `Restart=on-failure` der Miner-Unit ab; der Timer prüft alle 2 min die API.
- Neustart nach 3 schlechten Prüfungen in Folge, nicht in den ersten 180 s nach dem Start.
- Keine Aktion, wenn die Unit gestoppt ist, der Prozess pausiert ist (SIGSTOP) oder `/run/miner.paused` (`PAUSE_FLAG`) existiert.
- Einstellbar über `Environment=` in `miner-watchdog.service`: `UNIT`, `API`, `GRACE`, `MAX_BAD`, `PAUSE_FLAG`.

**Windows** (`deploy/miner/windows/`, PowerShell als Administrator, als der Benutzer, unter dem der Miner laufen soll):

```powershell
powershell -ExecutionPolicy Bypass -File install-miner-tasks.ps1 `
  -MinerExe "<MINER_DIR>\SRBMiner-MULTI.exe" `
  -MinerArgs "--algorithm <algo> --pool <pool:port> --wallet <wallet> --api-enable --api-port 21550"
```

- Legt `MinerStart` an (bei Anmeldung, in der Benutzersitzung, Neustart bei Fehler, nie doppelt)
  und `MinerWatchdog` (alle 2 min, unsichtbar).
- Statt der exe kann `-MinerExe` auch ein eigenes Start-Programm oder eine `.bat` sein.
- Watchdog: startet `MinerStart`, wenn der Prozess fehlt; beendet und startet neu nach 3
  Prüfungen ohne Hashrate. Nichts, solange `<STATE_DIR>\paused.flag` existiert.
  Protokoll: `<STATE_DIR>\watchdog.log`.
- Damit der Miner nach einem Neustart des PCs ohne Eingriff läuft, braucht Windows eine
  automatische Anmeldung (z. B. Sysinternals Autologon) – sonst startet `MinerStart` erst bei der Anmeldung.

> Die Windows-Skripte sind nicht auf einem Windows-Rechner getestet worden; vor dem
> Produktiveinsatz einmal von Hand prüfen (`schtasks /query /tn MinerWatchdog`, Log ansehen).

## Benchmarks

Benchmarks werden getrennt von der Live-Telemetrie gespeichert (sie ändern nie einen Health-State) und nur
bei gleichen Bedingungen verglichen. Jeder Request wird gestreamt, damit die TTFT messbar ist.

**Messmethode 2.** Das erste erzeugte Token – Antwort *oder* Denken (`reasoning_content` / `reasoning`) –
beendet den Prefill. Wer nur Antwort-Tokens zählt, steckt die ganze Denkphase eines Thinking-Modells in die TTFT
und teilt alle Tokens durch das kurze Antwortfenster; so zeigte eine schwächere Karte den doppelten Decode einer
stärkeren. Die Methode gehört zu den gespeicherten Bedingungen: Läufe einer älteren Methode werden nie mit neuen
verglichen, und eine veraltete Bestwert-Reihe wird durch den ersten Lauf des aktuellen Codes ersetzt.

### Standard-Suite std-v1

Ein Knopf pro Engine startet eine feste Testmatrix unter festen Bedingungen, damit Rechner vergleichbar sind:

- **Bedingungen in jedem Request:** Denken aus (`chat_template_kwargs.enable_thinking=false`), feste
  Ausgabelänge (`ignore_eos` + `max_tokens`), Prompt-Cache aus (`cache_prompt=false` plus eindeutiges
  Nonce-Präfix), Temperatur 0. Ein verworfener Warmup, dann 5 gemessene Läufe (3 bei tiefem Kontext). Jeder Test
  liefert Median, p95 und Variationskoeffizienten; *stabil* ist er bei cv ≤ 10 % mit mindestens 3 Werten.
- **Tests:** `ttft_short` (Latenz), `tg128` (Decode), `tool_json` (Latenz + gültiges JSON mit den verlangten
  Schlüsseln), `conc1` / `conc4` (Requests wirklich parallel, Completion-Tokens über die Wandzeit der Runde),
  `pp512`, `pp4k` (Prefill), `cache_reuse` (TTFT eines gecachten gegenüber einem kalten Request, pro Paar),
  `think` (Denken an), `tg128_d16k` (Decode hinter 16k Tokens Kontext). Erweitert, nur auf Wunsch: `pp32k`,
  `tg128_d64k`.
- **Zeitbudget:** 5, 15 oder 30 Minuten pro Engine (Standard 5). Billige Tests zuerst; die Dauer jedes Tests
  wird aus den schon gemessenen Raten vorausberechnet, ein Test, der nicht passt, wird mit seiner Prognose
  übersprungen – nie begonnen und abgebrochen. Engines auf verschiedenen Rechnern laufen parallel.
- **Miner:** Bei ausgeschaltetem Gate wird ein laufender Miner des Rechners für den Lauf pausiert und danach
  fortgesetzt (zurückgenommen wird nur eine Pause dieses Laufs; ein unbekannter Miner-Zustand wird nie
  angefasst). Bei eingeschaltetem Gate übernimmt das Gate. Der Miner-Zustand wird mit jedem Ergebnis gespeichert.
- **Leistung:** die mittlere GPU-Leistung des Rechners im Zeitfenster jedes Tests und tok/W für die
  tok/s-Tests. Fehlende Samples bleiben leer mit Grund, nichts wird aufgefüllt.
- Der Vergleich zeigt pro Engine und Test das neueste stabile Ergebnis und markiert instabile Werte, Engines,
  die „Denken aus“ ignorieren, ungültiges JSON und übersprungene Tests mit Grund.

Gemessen auf den Rechnern des Autors (Budget 5 min, alle drei parallel): RTX 5090 60 s, RTX 5080 75 s,
2× RTX 3090 mit teils ausgelagertem Modell 195 s (drei teure Tests per Budget übersprungen).

## Grenzen

- Rechner werden parallel abgefragt (bis 64 gleichzeitig), ein Durchlauf dauert so lange wie der
  langsamste Rechner. Das Ergebnis wird kurz zwischengespeichert, mehrere offene Browser kosten
  keine zusätzlichen Abfragen.
- Zwei gleichzeitig offene Konfig-Seiten überschreiben sich nicht: Der Server lehnt das Speichern
  eines veralteten Stands ab. Änderungen stehen in `config-changes.log`.
- Übersichtlich bis etwa 10–12 Engines; technisch sind ~50 möglich (Datenmenge ~4 KiB pro Engine und Abfrage).
- Ein Request kann auf dem Collect-Lock warten, während eine Sampler-Wave läuft — die Wartezeit ist etwa
  so lang wie der Timeout des langsamsten Rechners. Innerhalb einer store-Instanz serialisieren die Locks
  Writer und Reader; WAL hilft nur über Verbindungen hinweg, und `busy_timeout` (5 s) fängt ein
  vorübergehendes "database is locked" ab.
- p95 ist exakt, solange die Proben seines Fensters noch in der Raw-Retention liegen. Danach werden die
  gespeicherten Per-Bucket-Perzentile gewichtet nach ihrer Anzahl kombiniert — das Beste, was der Speicher
  dann noch kann.

## Tests

```bash
python3 -m unittest discover tests      # 308 Tests, nur Standardbibliothek
```

307 sind grün, 1 ist ein erwarteter Fehlschlag für einen dokumentierten offenen Bug (`_finish`: busy ohne
Rate zeigt Phase prefill, was ein per-Adapter-Flag braucht). `tests/README.md` listet die offenen Punkte und
was die Suites decken. Testläufe nutzen Platzhalterwerte in `/tmp/<paket>/`, nie eine Kopie der
Produktionsconfig mit Keys oder Passwort-Hash, und starten den Dienst nicht neu.

## Lizenz

MIT – siehe [LICENSE](LICENSE).
