# Data Express Agent 0.5.6

- Fecha de preparación: 22 de diciembre de 2026
- Base: 0.5.5

## Comprobación en el servidor de respaldos

Hasta 0.5.5, el agente leía cada ZIP de vuelta por la red para comprobarlo. En redes de 200 a 300 Mbps eso duplicaba el tiempo de red. Ahora el destino calcula la huella SHA-256 y solo regresa el resultado.

- **Carpeta compartida de Windows:** requiere instalar el comprobador en el servidor de respaldos con `Instalar-Comprobador-Respaldos.cmd`.
- **SFTP:** usa `sha256sum` por SSH, sin instalar nada, si la cuenta puede ejecutar comandos.

**Regla de seguridad:** solo se acepta una huella idéntica a la calculada al enviar. Si el destino no responde, tarda demasiado o devuelve otra, el agente relee el ZIP completo por la red. El `.bak` se borra únicamente después de una comprobación correcta.

Si el comprobador no responde, no se vuelve a intentar en 10 minutos, para no demorar cada base. Los ZIP de menos de 16 MB se releen por la red, porque es más rápido.

## El comprobador

- Tarea programada `DataExpress-Comprobador`, con la cuenta LOCAL SERVICE. Inicia con Windows y se reinicia si falla.
- Solo tiene lectura sobre los respaldos y escritura en `.dataexpress-verify`, donde recibe las solicitudes.
- Solo lee archivos `.part` dentro de la carpeta configurada. No sigue enlaces, no abre puertos y no borra respaldos.
- Atiende a varios servidores: si hay fila, avisa que sigue trabajando.
- Se quita con `installer\Install-BackupVerifier.ps1 -Uninstall`.

La carpeta que se indica al instalarlo debe ser la misma que apunta el destino en el panel. Si el destino es `\\nas\respaldos\ti`, es la ruta local de `ti`.

## Panel

El historial distingue "comprobar en el destino" y "comprobar por la red".

## Actualización

`installer\Update-DataExpressAgent.ps1` en cada servidor con agente. El modo directo SMB no usa el comprobador.
