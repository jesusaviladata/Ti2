# Data Express Agent 0.5.4

- Fecha de preparación: 22 de diciembre de 2026
- Base: 0.5.3. Incluye su nuevo ciclo de respaldo (ver `CAMBIOS-AGENTE-0.5.3.md` en el repositorio).

## Tamaño de las bases

La lista de bases incluye el tamaño de los archivos de datos de cada una, sin contar el log. Con eso el panel permite:

- Filtrar por tamaño: menos de 1 GB, de 1 a 10, de 10 a 50 y más de 50.
- Seleccionar de una vez todas las bases mostradas.
- Elegir el orden: primero las pequeñas, primero las grandes o por nombre. El agente respalda en ese orden.
- Ver el total seleccionado y la base más grande.

Los planes automáticos ahora permiten elegir bases. Antes incluían siempre todas las de la instancia. Así se puede tener un plan para las bases pequeñas y otro para las grandes, a distinta hora.

El tamaño se lee de `sys.master_files`, que requiere el permiso `CREATE ANY DATABASE` que ya concede `Configurar-Permisos-SQL.cmd`. Sin ese permiso la lista funciona igual, pero sin tamaños.

## Ciclo de respaldo (desde 0.5.3)

Una base a la vez: crea el `.bak`, lo valida, escribe el ZIP directamente en el destino, lo comprueba y borra el `.bak` antes de seguir. Nunca reemplaza un respaldo anterior.

## Actualización

`installer\Update-DataExpressAgent.ps1`. Conserva la identidad y la vinculación.
