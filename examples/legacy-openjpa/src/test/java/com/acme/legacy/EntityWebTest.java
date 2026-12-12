package com.acme.legacy;

import static org.junit.jupiter.api.Assertions.assertEquals;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;

/**
 * Entities in the web layer after the transaction: what OpenJPA answered (lazy associations it had not loaded read as
 * null, in JSON and in code; changes made in a controller are not written by a later transaction) must stay the same
 * on every Hibernate version.
 */
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
class EntityWebTest {
    @Value("${local.server.port}")
    int port;
    @Autowired
    ParentService svc;

    @Test
    void answersAsWithOpenJpa() throws Exception {
        svc.init();
        HttpClient http = HttpClient.newHttpClient();
        String[][] cases = {
            {"/plain/1", "200 {\"id\":1,\"name\":\"p1\",\"children\":null,\"owner\":null,\"note\":\"note-p1\"}"},
            {"/plain/2", "200 {\"id\":2,\"name\":\"p2\",\"children\":null,\"owner\":null,\"note\":\"note-p2\"}"},
            {"/children/1", "200 {\"id\":1,\"name\":\"p1\",\"children\":[{\"id\":11,\"name\":\"c11\"},{\"id\":12,\"name\":\"c12\"}],\"owner\":null,\"note\":\"note-p1\"}"},
            {"/owner/1", "200 {\"id\":1,\"name\":\"p1\",\"children\":null,\"owner\":{\"id\":1,\"name\":\"o1\"},\"note\":\"note-p1\"}"},
            {"/all", "200 [{\"id\":1,\"name\":\"p1\",\"children\":null,\"owner\":null,\"note\":\"note-p1\"},{\"id\":2,\"name\":\"p2\",\"children\":null,\"owner\":null,\"note\":\"note-p2\"}]"},
            {"/child/11", "200 {\"id\":11,\"name\":\"c11\"}"},
            {"/kid/11", "200 {\"label\":\"k\",\"child\":{\"id\":11,\"name\":\"c11\"}}"},
            {"/count/1", "200 null"},
            {"/ownerName/1", "200 null"},
            {"/ownerName/2", "200 null"},
            {"/ownerOpt/1", "200 null"},
            {"/kids/1", "200 no kids"},
            {"/dirty/1", "200 p1"},
            {"/distinct", "200 [p1, p2] [1]"},
            {"/holidays", "200 2,1,1"},
            {"/averages", "200 2,3,1"},
            {"/fetch", "200 1,2,2,1/2"},
            {"/bulk", "200 2"}
        };
        for (String[] c : cases) {
            HttpResponse<String> r = http.send(HttpRequest.newBuilder(URI.create("http://localhost:" + port + c[0])).build(),
                    HttpResponse.BodyHandlers.ofString());
            assertEquals(c[1], r.statusCode() + " " + r.body(), c[0]);
        }
    }
}
