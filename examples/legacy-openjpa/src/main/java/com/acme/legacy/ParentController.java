package com.acme.legacy;

import java.util.List;
import java.util.Objects;
import java.util.Optional;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class ParentController {
    private final ParentService svc;

    public ParentController(ParentService svc) {
        this.svc = svc;
    }

    @GetMapping("/plain/{id}")
    public Parent plain(@PathVariable long id) { return svc.plain(id); }

    @GetMapping("/children/{id}")
    public Parent children(@PathVariable long id) { return svc.withChildren(id); }

    @GetMapping("/owner/{id}")
    public Parent owner(@PathVariable long id) { return svc.withOwner(id); }

    @GetMapping("/all")
    public List<Parent> all() { return svc.all(); }

    @GetMapping("/child/{id}")
    public Child child(@PathVariable long id) { return svc.child(id); }

    @GetMapping("/kid/{id}")
    public Kid kid(@PathVariable long id) { return new Kid("k", svc.child(id)); }

    @GetMapping("/count/{id}")
    public String count(@PathVariable long id) {
        Parent p = svc.plain(id);
        return p.getChildren() == null ? "null" : String.valueOf(p.getChildren().size());
    }

    @GetMapping("/ownerName/{id}")
    public String ownerName(@PathVariable long id) {
        Parent p = svc.plain(id);
        return p.getOwner() == null ? "null" : p.getOwner().getName();
    }

    @GetMapping("/ownerOpt/{id}")
    public String ownerOpt(@PathVariable long id) {
        Parent p = svc.plain(id);
        return Optional.ofNullable(p.getOwner()).map(Owner::getName).orElse("null");
    }

    @GetMapping("/kids/{id}")
    public String kids(@PathVariable long id) {
        Parent p = svc.plain(id);
        if (Objects.nonNull(p.getChildren()) && !p.getChildren().isEmpty()) {
            return "kids " + p.getChildren().size();
        }
        return "no kids";
    }

    @GetMapping("/distinct")
    public String distinct() { return svc.parentNamesByChild() + " " + svc.ownedByOwnerName(); }

    @GetMapping("/holidays")
    public String holidays() { return svc.holidays(new java.util.GregorianCalendar(2024, 11, 25, 10, 30).getTime()); }

    @GetMapping("/averages")
    public String averages() { return svc.averages(); }

    @GetMapping("/fetch")
    public String fetch() { return svc.fetchJoins(); }

    @GetMapping("/bulk")
    public String bulk() { return String.valueOf(svc.renameChildren("p1")); }

    @GetMapping("/dirty/{id}")
    public String dirty(@PathVariable long id) {
        Parent p = svc.plainRw(id);
        p.setName("changed");
        svc.touch();
        String after = svc.name(id);
        svc.rename(id, "p" + id);
        return after;
    }

    @ExceptionHandler(Exception.class)
    public ResponseEntity<String> error(Exception e) {
        Throwable t = e;
        while (t.getCause() != null && t.getCause() != t) {
            t = t.getCause();
        }
        String m = t.getClass().getSimpleName() + ": " + t.getMessage();
        return ResponseEntity.status(HttpStatus.INTERNAL_SERVER_ERROR).body("ERROR " + (m.length() > 160 ? m.substring(0, 160) : m));
    }
}
