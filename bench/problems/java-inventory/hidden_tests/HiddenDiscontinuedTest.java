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
class HiddenDiscontinuedTest {
    @Autowired MockMvc mvc;

    private void add(String name, int qty) throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON)
                .content("{\"name\":\"" + name + "\",\"quantity\":" + qty + "}"))
            .andExpect(status().isCreated());
    }

    private void discontinue(long id, String body, int expected) throws Exception {
        mvc.perform(patch("/items/" + id + "/discontinued").contentType(MediaType.APPLICATION_JSON)
                .content(body)).andExpect(status().is(expected));
    }

    @Test void newItemIsNotDiscontinued() throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON)
                .content("{\"name\":\"a\",\"quantity\":1}"))
            .andExpect(status().isCreated()).andExpect(jsonPath("$.discontinued").value(false));
        mvc.perform(get("/items/1")).andExpect(jsonPath("$.discontinued").value(false));
    }

    @Test void patchSetsTheFlag() throws Exception {
        add("a", 1);
        mvc.perform(patch("/items/1/discontinued").contentType(MediaType.APPLICATION_JSON)
                .content("{\"discontinued\":true}"))
            .andExpect(status().isOk()).andExpect(jsonPath("$.discontinued").value(true))
            .andExpect(jsonPath("$.name").value("a"));
        mvc.perform(get("/items/1")).andExpect(jsonPath("$.discontinued").value(true));
    }

    @Test void discontinuedItemsAreNotLowStock() throws Exception {
        add("a", 1); add("b", 2);
        discontinue(1, "{\"discontinued\":true}", 200);
        mvc.perform(get("/items/low-stock")).andExpect(status().isOk())
            .andExpect(jsonPath("$.length()").value(1)).andExpect(jsonPath("$[0].name").value("b"));
        discontinue(1, "{\"discontinued\":false}", 200);
        mvc.perform(get("/items/low-stock")).andExpect(status().isOk())
            .andExpect(jsonPath("$.length()").value(2)).andExpect(jsonPath("$[0].name").value("a"));
    }

    @Test void unknownIdAndBadBody() throws Exception {
        discontinue(99, "{\"discontinued\":true}", 404);
        add("a", 1);
        discontinue(1, "{}", 400);
    }
}
