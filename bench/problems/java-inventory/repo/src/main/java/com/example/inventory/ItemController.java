package com.example.inventory;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/items")
public class ItemController {
    public record NewItem(String name, Integer quantity) {}

    public record QuantityChange(Integer quantity) {}

    private final Map<Long, Item> items = new ConcurrentHashMap<>();
    private final AtomicLong ids = new AtomicLong(1);

    @PostMapping
    public ResponseEntity<Item> create(@RequestBody NewItem body) {
        if (body.name() == null || body.name().isBlank() || body.quantity() == null || body.quantity() < 0) {
            return ResponseEntity.badRequest().build();
        }
        Item item = new Item(ids.getAndIncrement(), body.name(), body.quantity());
        items.put(item.id(), item);
        return ResponseEntity.status(HttpStatus.CREATED).body(item);
    }

    @GetMapping
    public List<Item> list() {
        List<Item> all = new ArrayList<>(items.values());
        all.sort((a, b) -> Long.compare(a.id(), b.id()));
        return all;
    }

    @GetMapping("/{id}")
    public ResponseEntity<Item> get(@PathVariable long id) {
        Item item = items.get(id);
        return item == null ? ResponseEntity.notFound().build() : ResponseEntity.ok(item);
    }

    @PutMapping("/{id}/quantity")
    public ResponseEntity<Item> setQuantity(@PathVariable long id, @RequestBody QuantityChange body) {
        Item old = items.get(id);
        if (old == null) return ResponseEntity.notFound().build();
        if (body.quantity() == null || body.quantity() < 0) return ResponseEntity.badRequest().build();
        Item updated = new Item(id, old.name(), body.quantity());
        items.put(id, updated);
        return ResponseEntity.ok(updated);
    }

    @DeleteMapping("/{id}")
    public ResponseEntity<Void> delete(@PathVariable long id) {
        return items.remove(id) == null ? ResponseEntity.notFound().build() : ResponseEntity.noContent().build();
    }
}
