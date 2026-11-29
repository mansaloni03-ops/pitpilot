# PitPilot

Cotture automatiche a fasi per il Pit Boss Navigator 1150 (PB1150G/GW).
Gira su un Raspberry Pi in casa; sull'iPhone si usa come app dalla schermata Home.

> Progetto non ufficiale, basato sulla libreria open source
> [pytboss](https://github.com/dknowles2/pytboss). Nessun legame con Pit Boss/Dansons.
> Il grill può prendere fuoco come qualsiasi affumicatore: non lasciarlo mai
> incustodito per ore senza nessuno in casa.

## Cosa fa

- **Programmi a fasi**: ogni fase ha una temperatura del grill e finisce alla prima
  condizione raggiunta: temperatura al cuore (sonda 1 o 2), tempo (anche contato da
  quando il grill è in temperatura) o tua conferma ("avvolgi nella carta, poi OK").
- **Fine cottura**: spegne il grill, mantiene caldo a 82 °C o lascia la temperatura.
- **Ricette da internet**: incolli il link o il testo, l'AI crea fasi, passaggi e
  ingredienti (scalabili con "Dose ×"). Prima di avviare puoi modificare tutto.
- **Avvisi sul telefono**: cambio fase, conferma richiesta, quasi pronto, stallo,
  sonda staccata, pellet finito ed errori del grill, grill offline, fine cottura.
- **Grafico** di grill e sonde; registro eventi.
- Se il Pi si riavvia, la cottura riprende dal punto in cui era.

### Limiti importanti

- Il Navigator 1150 accetta solo queste temperature: 82, 93, 107, 121, 148, 176,
  204, 232, 246, 260 °C (180–500 °F). L'app sceglie la più vicina e te lo dice.
- L'app **non accende** il grill: accendilo dal pannello, poi avvia il programma.
- Se il grill non risponde, resta all'ultima temperatura impostata; l'app ti avvisa
  e riprova.

## Cosa serve

- Raspberry Pi 4 o 5 (o qualsiasi computer Linux sempre acceso), con alimentatore e microSD.
- Un account [Tailscale](https://tailscale.com) gratuito, per aprire l'app da fuori
  casa con HTTPS (necessario anche per le notifiche su iPhone).
- iPhone con iOS 16.4 o successivo.
- Facoltativo: chiave API Anthropic per l'import ricette (pochi centesimi a ricetta).

## Installazione sul Pi

```bash
sudo apt update && sudo apt install -y python3-venv bluez
sudo useradd -r -m -d /var/lib/pitpilot pitpilot
sudo mkdir -p /opt/pitpilot && sudo cp -r . /opt/pitpilot && cd /opt/pitpilot
sudo python3 -m venv .venv && sudo .venv/bin/pip install .
sudo cp pitpilot.env.example /etc/pitpilot.env && sudo chmod 600 /etc/pitpilot.env
sudo nano /etc/pitpilot.env           # compila trasporto, ID grill, chiave API
sudo cp pitpilot.service /etc/systemd/system/
sudo systemctl enable --now pitpilot
```

Accesso sicuro da casa e da fuori:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8000        # stampa l'indirizzo https://<nome>.ts.net
```

Sull'iPhone: installa Tailscale, accedi con lo stesso account, apri l'indirizzo
`https://…ts.net` in Safari → Condividi → **Aggiungi alla schermata Home**. Apri
l'app dalla Home, vai su **Avvisi** → **Attiva notifiche**.

## Provarla senza grill

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
GRILL_TRANSPORT=sim SIM_SPEED=60 .venv/bin/uvicorn pitpilot.server:app --port 8000
```

Con `SIM_SPEED=60` un minuto simulato dura un secondo. Test: `.venv/bin/pytest`.

## Struttura

- `pitpilot/engine.py`: il "regista" che esegue le fasi.
- `pitpilot/grill.py`: collegamento al grill (pytboss) e simulatore.
- `pitpilot/recipe_ai.py`: da ricetta a programma con Claude.
- `pitpilot/notify.py`: notifiche Web Push.
- `pitpilot/server.py` e `pitpilot/static/`: API e web app.

## Installazione su Oracle Cloud (gratis)

Lo script `deploy/oracle-init.sh` installa tutto da solo su un server Ubuntu 24.04
"Always Free" di Oracle: app, HTTPS automatico (indirizzo `https://<ip>.sslip.io`)
e aggiornamenti notturni dal repository. Va incollato nel campo
"Cloud-init script" quando si crea il server, dopo aver scritto il PIN.
Nella rete del server vanno aperte le porte TCP 80 e 443.
