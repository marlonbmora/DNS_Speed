# DNS_Speed — Monitoreo de OLT VSOL

Colector de métricas para OLT VSOL (V1600D / V1600G / V2724 y similares). Se conecta
por SSH a intervalos regulares y guarda CPU, memoria, sesiones de gestión, tamaño de
la tabla MAC y estado de ONUs en un CSV, para poder ver la evolución en el tiempo.

Nació de un caso concreto: una OLT con el CPU clavado al 100%. Una sola foto no basta
para diagnosticar eso — hace falta la serie de tiempo, para distinguir entre carga por
tráfico (sube en horario pico) y carga por control-plane (constante a toda hora).

## Instalación

```bash
pip install -r requirements.txt
cp .env.example .env
```

Edita `.env` con los datos de tu OLT. **El archivo `.env` está en `.gitignore` y nunca
debe subirse al repositorio.**

## Uso

```bash
python olt_monitor.py             # muestrea cada INTERVAL segundos hasta Ctrl-C
python olt_monitor.py --once      # una sola muestra
python olt_monitor.py --raw       # guarda además la salida cruda de cada comando
python olt_monitor.py --interval 30
```

Los CSV quedan en `data/olt_AAAAMMDD.csv`, un archivo por día. Con `--raw` se guarda
también `data/raw/<timestamp>.txt` con la salida completa de cada comando, útil cuando
el parser no reconoce el formato de tu firmware.

Para dejarlo corriendo días:

```bash
nohup python olt_monitor.py > monitor.log 2>&1 &
```

## Columnas del CSV

| Columna | Significado |
|---|---|
| `timestamp` | Momento de la muestra, UTC |
| `cpu_pct` | % de CPU |
| `mem_pct` | % de memoria |
| `sessions` | Sesiones de gestión activas (vty/ssh/telnet/web) |
| `mac_entries` | Entradas en la tabla MAC |
| `onu_online` / `onu_offline` | Conteo de ONUs por estado |
| `collect_ms` | Cuánto tardó la captura — si sube mucho, la OLT está ahogada |
| `error` | Vacío si todo fue bien |

## Cómo leer los datos

- **CPU constante al 100%, sin variación horaria** → control-plane. Sospecha de SNMP
  agresivo, escaneo/fuerza bruta contra la gestión expuesta, o un loop de capa 2.
- **CPU que sube en horario pico** → carga real de tráfico o storm de broadcast.
- **`sessions` alto o variable** → alguien está entrando, o bots intentando entrar.
  Si la IP de gestión es pública, esto es lo primero a revisar.
- **`onu_offline` fluctuando** → ONUs flapeando; el proceso OMCI se come el CPU.
- **`mac_entries` creciendo sin parar** → posible loop o MAC flooding.
- **`collect_ms` creciendo** → la OLT ya no responde a tiempo; señal de saturación real.

## Compatibilidad de comandos

La CLI de VSOL cambia entre modelos y versiones de firmware. El script prueba varios
comandos por métrica (`COMMAND_CANDIDATES` en `olt_monitor.py`) y se queda con el
primero que responda. Si alguna columna sale vacía, corre con `--raw`, mira la salida
cruda y agrega el comando correcto de tu equipo a esa lista.

Si Netmiko no detecta el prompt, prueba `OLT_DEVICE_TYPE=generic` en el `.env`.

## Seguridad

La gestión de una OLT no debería estar expuesta a internet. Si tu OLT tiene IP pública
en el puerto de administración, recibe escaneo y fuerza bruta constante, y eso por sí
solo puede mantener el CPU al 100%. Restringe el acceso por ACL a tus IPs de gestión,
desactiva Telnet y HTTP, y muévela detrás de VPN.
