# Data Express Agent 0.5.3

- Fecha de preparación: 22 de diciembre de 2026
- Base: 0.5.2
- Requiere actualizar también el backend: el resultado ahora es por base.

## Corregido: un respaldo podía reemplazar a otro

Hasta 0.5.2 el ZIP se llamaba `Fecha\Backup_Fecha.zip`. Un segundo respaldo del mismo tipo y día lo reemplazaba, tanto en el servidor como en el destino. Pasaba con más de 100 bases (se dividen en lotes), con dos servidores que usaran el mismo destino, y al combinar un respaldo manual con uno automático.

Ahora cada base tiene su propio ZIP, en la carpeta de su servidor y con la hora:

```
<destino>\SRV132\2026-12-22\Hotel_2026-12-22_020000.zip
<destino>\SRV132\2026-12-22\DIFERENCIAL\Hotel_2026-12-22_020000_DIF.zip
```

Si el nombre ya existe se usa `_2`, `_3`… Nunca se reemplaza un archivo.

## Nuevo ciclo: una base a la vez

| Antes | Ahora |
|---|---|
| `.bak` de todas las bases y después un ZIP, ambos en el servidor | Solo el `.bak` de la base en turno |
| El ZIP se creaba en el servidor y luego se copiaba | El ZIP se escribe directamente en el destino |
| Requería el doble de la suma de todas las bases | Requiere el espacio de una sola base |

Para cada base:

1. Comprueba el espacio para esa base y deja libre la reserva (10 GB por defecto).
2. Crea el `.bak` con la compresión de SQL Server y lo valida con `RESTORE VERIFYONLY`. Si la edición no admite compresión, lo crea sin ella.
3. Escribe el ZIP en el destino (SMB o SFTP) con un nombre temporal.
4. Relee el ZIP completo del destino y compara su SHA-256. Solo entonces recibe su nombre final.
5. Borra el `.bak` y continúa con la siguiente.

**Fallos:**
- Si falla una base, las demás continúan. El panel muestra cuáles fallaron.
- Un envío fallido se intenta 3 veces. Si no se logra, el `.bak` se conserva en `Fecha\.work\` y se puede reintentar desde el panel sin repetir el respaldo.
- Si el panel no responde a mitad del proceso, los respaldos continúan.

**Estimación de espacio:** la primera vez se usa el tamaño asignado de la base. Después, el tamaño real del último `.bak` más 50 %. Se guarda en `.dataexpress-backup-sizes.json`, en la raíz de respaldo.

**Destino local** (sin servidor de respaldos): el ZIP y el `.bak` de la base en turno sí conviven, porque están en el mismo disco.

**Destino directo SMB** (`smb_direct`): sigue sin usar disco local. Ahora guarda en la carpeta de su servidor.

## Limitaciones

- El agente no borra respaldos antiguos del destino.
- Falta una prueba de extremo a extremo con SQL Server real, incluida una restauración.

## Compatibilidad

- Los ZIP de versiones anteriores con entrega fallida se pueden reintentar.
- Actualización: `installer\Update-DataExpressAgent.ps1`. Conserva la identidad y la vinculación.
