# Data Express Agent 0.5.7

- Fecha de preparación: 22 de diciembre de 2026
- Base: 0.5.6

## Limpieza más segura

- **Conserva archivos recientes.** Por defecto no toca los de los últimos 30 días. El número se cambia en el panel.
- **Se elige qué limpiar.** Por defecto, los cinco objetivos: Log, LogSec, LogsRadian, Respuesta y BD_log.txt.
- **Una propiedad necesita al menos dos objetivos de Ipsofactu en `core`, en cualquier nivel.** Antes, una carpeta directa bajo la raíz se aceptaba solo por tener `core`. Las dudosas se informan y no se limpian.

## Lista de propiedades guardada

Al validar y guardar la raíz se guarda la lista de propiedades. Las simulaciones la usan sin volver a recorrer el disco, y antes de limpiar comprueban que cada una siga siendo una propiedad. Se pueden excluir carpetas. La validación muestra en cuáles se buscó más y ahora puede durar hasta 15 minutos.

Las propiedades nuevas no se agregan solas: hay que validar la raíz otra vez.

## Propiedades ya limpias

Una propiedad que quedó limpia no vuelve a aparecer durante 7 días. Sigue pendiente si algún archivo no se pudo borrar. El panel permite incluirlas de todos modos. Si cambia la regla o la raíz, se revisan de nuevo.

## Lotes automáticos

Con más de 200,000 archivos se confirma una vez y el agente continúa hasta terminar, con las mismas propiedades, carpetas y fecha de corte. Si en un lote no logra borrar nada, se detiene.

## Limpieza programada

Se eligen días y hora. Requiere la lista guardada y conservar al menos 7 días. El resultado por propiedad queda en el historial y se avisa en las notificaciones, también cuando el agente estaba desconectado.

## Al actualizar

El panel rechaza limpiar con agentes anteriores a 0.5.7, porque ignorarían los días a conservar. Después de actualizar, valide y guarde la raíz de cada servidor.
