# Data Express Agent 0.5.5

- Fecha de preparación: 22 de diciembre de 2026
- Base: 0.5.4
- El backend requiere la migración `0013`, que se aplica sola al arrancar.

## Adelanta la siguiente base

Mientras se envía una base, el agente crea el `.bak` de la siguiente. Antes esperaba a terminar el envío.

- **Solo si cabe:** revisa el espacio libre, respetando la reserva. Si no cabe, espera a que la anterior se envíe y se borre, como en 0.5.3.
- **Máximo dos `.bak` a la vez:** uno enviándose y otro creándose o listo.
- No cambia ninguna comprobación: cada `.bak` se valida y cada ZIP se relee del destino antes de borrar el origen.

La mejora depende de los tamaños. Con tiempos simulados proporcionales a una red de 1 Gbps:

| Bases | Antes | Ahora |
|---|---|---|
| 10 de 35 GB | 79 min | 44 min |
| 100 de 1 GB y 1 de 250 GB | 81 min | 70 min |

Una base muy grande marca el mínimo, porque no puede adelantarse a sí misma.

## Tiempo de cada paso

Cada base informa cuántos segundos tardó en crear el `.bak`, validarlo, calcular su huella, esperar turno, enviarse y comprobarse. El panel lo muestra en el historial, con la velocidad de SQL y de la red, y resalta el paso más lento. La duración del historial incluye ahora el envío.

El modo directo SMB no informa estos tiempos.

## Actualización

`installer\Update-DataExpressAgent.ps1`. Conserva la identidad y la vinculación.
