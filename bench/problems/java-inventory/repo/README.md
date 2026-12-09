# Inventory API

Spring Boot 3 (Java 21) inventory service with an in-memory store.

## Test
    ./mvnw -q -B test

## Run
    ./mvnw -q -B spring-boot:run      # honours $PORT, default 8080

## API
- `POST /items {name, quantity}` -> 201 `{id,name,quantity}` (400 if name blank or quantity < 0)
- `GET /items`, `GET /items/{id}` (404), `PUT /items/{id}/quantity {quantity}`, `DELETE /items/{id}` -> 204
