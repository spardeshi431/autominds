package com.example.inventory;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.MediaType;
import org.springframework.test.annotation.DirtiesContext;
import org.springframework.test.web.servlet.MockMvc;

@SpringBootTest
@AutoConfigureMockMvc
@DirtiesContext(classMode = DirtiesContext.ClassMode.AFTER_EACH_TEST_METHOD)
class HiddenLowStockTest {
    @Autowired MockMvc mvc;

    private void add(String name, int qty) throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON)
                .content("{\"name\":\"" + name + "\",\"quantity\":" + qty + "}"))
            .andExpect(status().isCreated());
    }

    @Test void defaultThresholdIsFive() throws Exception {
        add("a", 4); add("b", 5); add("c", 6);
        mvc.perform(get("/items/low-stock")).andExpect(status().isOk())
            .andExpect(jsonPath("$.length()").value(1)).andExpect(jsonPath("$[0].name").value("a"));
    }

    @Test void thresholdIsStrictlyLessThan() throws Exception {
        add("a", 9); add("b", 10); add("c", 11);
        mvc.perform(get("/items/low-stock").param("threshold", "10")).andExpect(status().isOk())
            .andExpect(jsonPath("$.length()").value(1)).andExpect(jsonPath("$[0].name").value("a"));
    }

    @Test void orderedByQuantityThenId() throws Exception {
        add("a", 3); add("b", 1); add("c", 3); add("d", 2);
        mvc.perform(get("/items/low-stock").param("threshold", "10")).andExpect(status().isOk())
            .andExpect(jsonPath("$[0].name").value("b")).andExpect(jsonPath("$[1].name").value("d"))
            .andExpect(jsonPath("$[2].name").value("a")).andExpect(jsonPath("$[3].name").value("c"));
    }

    @Test void noMatchIsEmptyArray() throws Exception {
        add("a", 50);
        mvc.perform(get("/items/low-stock")).andExpect(status().isOk()).andExpect(jsonPath("$.length()").value(0));
    }

    @Test void zeroThresholdIsEmpty() throws Exception {
        add("a", 0);
        mvc.perform(get("/items/low-stock").param("threshold", "0")).andExpect(status().isOk())
            .andExpect(jsonPath("$.length()").value(0));
    }

    @Test void invalidThresholdIs400() throws Exception {
        mvc.perform(get("/items/low-stock").param("threshold", "3")).andExpect(status().isOk());
        mvc.perform(get("/items/low-stock").param("threshold", "abc")).andExpect(status().isBadRequest());
        mvc.perform(get("/items/low-stock").param("threshold", "-1")).andExpect(status().isBadRequest());
    }

    @Test void itemByIdStillWorks() throws Exception {
        add("a", 1);
        mvc.perform(get("/items/1")).andExpect(status().isOk()).andExpect(jsonPath("$.name").value("a"));
    }
}
