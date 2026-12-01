# Serverless REST API Template

Plantilla de una API REST con FastAPI, AWS Lambda, API Gateway REST API v1 y DynamoDB. La API se despliega en un endpoint regional público.

## Endpoints

- `GET /health` y `GET /healts`: health check, sin dependencia de DynamoDB.
- `POST /items`: crea un elemento y genera su `id` con UUID v4; requiere API Key.
- `GET /items`: lista elementos; acepta `limit` (1-100) y `next_token`.
- `GET /items/{id}`: obtiene un elemento.
- `PUT /items/{id}`: reemplaza su documento completo; requiere API Key. Por defecto devuelve 404 si el elemento no existe. Con `ALLOW_CLIENT_ID_UPSERT=true`, también lo crea usando el `id` de la ruta.
- `PATCH /items/{id}`: combina los campos recibidos con el documento actual; requiere API Key.
- `DELETE /items/{id}`: elimina el elemento; requiere API Key.

Las escrituras protegidas deben enviar el API Key en el header `x-api-key`. SAM crea una clave y un Usage Plan por API; obtén el valor desde API Gateway y distribúyelo como secreto, nunca lo guardes en el repositorio. Las lecturas y los health checks siguen siendo públicos y están sujetos al throttling de etapa de API Gateway.

Los cuerpos de `POST` y `PUT` requieren `name`, `description` y `status`; `metadata` es opcional y por defecto queda como `{}`. El modelo Pydantic rechaza campos adicionales en la raíz. Para atributos propios de cada dominio, usa `metadata`, que acepta un objeto JSON anidado:

```json
{
	"name": "Example",
	"description": "Example item",
	"status": "active",
	"metadata": {"custom_attribute": "value"}
}
```

`PATCH` acepta cualquier subconjunto de esos campos, rechaza campos desconocidos y valores `null`; combina solo el primer nivel, así que enviar `metadata` reemplaza el objeto metadata completo. Las respuestas individuales tienen la forma `{"id":"...","data":{...}}`; la lista responde `{"items":[...],"next_token":null}`. Para adaptar el esquema, modifica `ItemData` y `ItemPatch` en `app.py`; mantén en `metadata` los atributos que deban seguir siendo dinámicos.

## Despliegue

Requisitos: AWS CLI configurado, AWS SAM CLI y una cuenta con permisos para crear Lambda, API Gateway, DynamoDB e IAM.

```sh
sam build
sam deploy --guided
```

Durante el despliegue, configura `AllowedOrigin` con el origen exacto del cliente web, por ejemplo `https://app.example.com`. Es un único origen y no tiene valor por defecto, por lo que debes indicarlo en cada despliegue. El stack muestra `ApiUrl` al terminar. Para probar localmente con SAM y Docker:

```sh
sam local start-api --parameter-overrides AllowedOrigin=http://localhost:3000 AllowClientIdUpsert=true
```

El parámetro SAM `AllowClientIdUpsert` configura la variable de entorno `ALLOW_CLIENT_ID_UPSERT` en Lambda y tiene valor por defecto `false`. Para habilitar el upsert al desplegar, pasa `AllowClientIdUpsert=true` a `sam deploy` o selecciónalo durante `sam deploy --guided`. `POST /items` continúa generando un UUID v4 independientemente de esta opción.

La plantilla está en [template.yaml](template.yaml). Define una `AWS::Serverless::Api` con endpoint regional y rutas explícitas para aplicar API Key solo a las operaciones de escritura. CORS permite el origen configurado y el header `x-api-key`.

## Autorización

Los endpoints de escritura comparten `Depends(verify_access)` en `app.py`; la lógica de negocio no conoce el mecanismo de autorización. `AccessMode` vale `api-key` por defecto. En ese modo FastAPI requiere que llegue `x-api-key`, mientras API Gateway valida el valor de la clave y aplica el Usage Plan. Si se ejecuta FastAPI fuera de API Gateway, esa comprobación de presencia **no valida el secreto**: configura autenticación real en el proxy/authorizer que la exponga.

La plantilla configura throttling best-effort en el stage para todos los métodos, incluidos los GET públicos: `StageThrottleRateLimit` (100 req/s por defecto) y `StageThrottleBurstLimit` (200 por defecto). Este límite es compartido por el stage y no es una cuota por usuario o consumidor.

Para migrar a JWT/OIDC, API Gateway HTTP API v2 ofrece `JwtAuthorizer` y soporta proveedores OIDC que publiquen issuer y audience compatibles. El ejemplo comentado en `template.yaml` muestra la configuración. Activá `AccessMode=jwt`, reemplazá `AWS::Serverless::Api` por `AWS::Serverless::HttpApi`, cambiá los eventos SAM de `Api` a `HttpApi` y marcá las rutas de escritura con `Auth.Authorizer: JwtAuthorizer`. La dependencia `verify_access` acepta el contexto de claims que Mangum recibe después de que API Gateway valide la firma, issuer y audience del JWT; los GET siguen públicos si no se les asigna authorizer. La lógica de negocio y las funciones de endpoint no necesitan cambios. Para RBAC, agrega validaciones explícitas de scopes/claims; la presencia de claims por sí sola no concede un rol.

## Seguridad y costos

- `POST`, `PUT`, `PATCH` y `DELETE` requieren `x-api-key` en el modo default; API Gateway rechaza claves ausentes o inválidas antes de invocar Lambda.
- `GET /items`, `GET /items/{id}`, `/health` y `/healts` no requieren clave y son públicos. No los uses para exponer datos privados sin añadir autorización.
- El API Key identifica una aplicación y habilita el Usage Plan, pero **no es autenticación de usuario ni autorización fuerte**. Una clave incluida en JavaScript o una app distribuida puede extraerse y reutilizarse. No la publiques en el frontend ni la almacenes en Git; rótala si se filtra. Úsala para límites de consumo, no para proteger datos sensibles ni decidir permisos por usuario.
- CORS permite al navegador leer respuestas solo desde el origen configurado en `AllowedOrigin`. CORS **no bloquea clientes que no sean navegadores ni sustituye autenticación**; la URL sigue siendo accesible desde Internet.
- Para datos sensibles, privados por usuario o con roles, migra a JWT/OIDC y verifica scopes/claims por usuario. El Usage Plan ayuda con cuotas y throttling, pero no es una garantía contra abuso.
- DynamoDB usa facturación bajo demanda. `GET /items` usa `Scan`, apropiada para una plantilla pequeña, pero puede ser costosa en tablas grandes.

## Desarrollo

Instala las dependencias de desarrollo y ejecuta la suite rápida. Usa `TestClient` con `InMemoryItemRepository`; no requiere Docker ni AWS:

```sh
pip install -r requirements-dev.txt
make test-unit
```

La suite de integración levanta DynamoDB Local con Docker Compose, construye la Lambda con SAM y prueba la API a través de `sam local start-api`. Requiere Docker con Compose, AWS SAM CLI y `curl`; no despliega ni llama a AWS:

```sh
make test-integration
```

`PYTHON` se puede sobrescribir si el intérprete no está en `.venv/bin/python`, por ejemplo `make test-unit PYTHON=python3`. `SAM_API_URL` permite cambiar el URL local de la API. DynamoDB Local y la API SAM se detienen al finalizar el target.

Para correr los chequeos individuales del pipeline:

```sh
ruff check .
sam validate --lint
sam build
```

## Integración continua

El workflow `.github/workflows/ci.yml` se ejecuta en cada push y pull request. GitHub Actions configura Python 3.12, instala las dependencias de desarrollo y ejecuta la suite unitaria rápida, Ruff y las validaciones/build de SAM. La suite de integración es optativa en CI porque requiere Docker y SAM CLI.

FastAPI genera OpenAPI y Swagger UI en `/openapi.json` y `/docs` al ejecutar la aplicación localmente. El Gateway desplegado solo expone las rutas y métodos declarados en `template.yaml`; la documentación no se publica allí.