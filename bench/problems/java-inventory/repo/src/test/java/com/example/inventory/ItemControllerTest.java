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
class ItemControllerTest {
    @Autowired MockMvc mvc;

    private void add(String name, int qty) throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON)
                .content("{\"name\":\"" + name + "\",\"quantity\":" + qty + "}"))
            .andExpect(status().isCreated());
    }

    @Test void createsItem() throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON).content("{\"name\":\"bolt\",\"quantity\":7}"))
            .andExpect(status().isCreated()).andExpect(jsonPath("$.id").value(1))
            .andExpect(jsonPath("$.name").value("bolt")).andExpect(jsonPath("$.quantity").value(7));
    }

    @Test void rejectsNegativeQuantity() throws Exception {
        mvc.perform(post("/items").contentType(MediaType.APPLICATION_JSON).content("{\"name\":\"bolt\",\"quantity\":-1}"))
            .andExpect(status().isBadRequest());
    }

    @Test void listsItems() throws Exception {
        add("a", 1); add("b", 2);
        mvc.perform(get("/items")).andExpect(status().isOk()).andExpect(jsonPath("$.length()").value(2))
            .andExpect(jsonPath("$[0].name").value("a"));
    }

    @Test void getsItemAnd404() throws Exception {
        add("a", 1);
        mvc.perform(get("/items/1")).andExpect(status().isOk());
        mvc.perform(get("/items/9")).andExpect(status().isNotFound());
    }

    @Test void updatesQuantity() throws Exception {
        add("a", 1);
        mvc.perform(put("/items/1/quantity").contentType(MediaType.APPLICATION_JSON).content("{\"quantity\":42}"))
            .andExpect(status().isOk()).andExpect(jsonPath("$.quantity").value(42));
    }

    @Test void deletesItem() throws Exception {
        add("a", 1);
        mvc.perform(delete("/items/1")).andExpect(status().isNoContent());
        mvc.perform(delete("/items/1")).andExpect(status().isNotFound());
    }
}
