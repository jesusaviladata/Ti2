# Data Express Agent 0.5.9

- Fecha de preparación: 23 de diciembre de 2026
- Base: 0.5.8

## Limpieza más ligera para el disco

- **Menos consultas al contar.** El tamaño y la fecha se toman del listado de cada carpeta, sin preguntar otra vez por cada archivo.
- **Menos consultas al borrar.** Se hace una sola comprobación por archivo, justo antes de borrarlo: si cambió desde la simulación, no se toca.
- **Los lotes continúan donde se quedaron.** Antes, cada lote volvía a revisar desde la primera propiedad.
- **Prioridad baja de disco y CPU.** La limpieza cede el paso a los portales y a SQL Server. En un servidor muy ocupado puede tardar más.

En una prueba con 12,000 archivos, el conteo usó 148 veces menos operaciones y el borrado 12 veces menos, con el mismo resultado. En un servidor real la mejora puede ser distinta.

## Lo que no cambia

La regla, los días a conservar, la lista de propiedades, los lotes de 200,000 y las extensiones protegidas. No se siguen enlaces ni se borra nada fuera de la raíz.

## Al actualizar

No hace falta volver a vincular el servidor ni validar la raíz. Actualice cuando no haya una simulación, una limpieza ni un backup en curso, porque el servicio se reinicia.
