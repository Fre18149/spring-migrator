package com.acme.legacy;

import java.util.List;
import javax.persistence.EntityManager;
import javax.persistence.PersistenceContext;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class ParentService {
    @PersistenceContext
    private EntityManager em;

    @Transactional
    public void init() {
        if (em.find(Owner.class, 1L) != null) {
            return;
        }
        Owner o = new Owner();
        o.setId(1L);
        o.setName("o1");
        em.persist(o);
        Parent p = new Parent();
        p.setId(1L);
        p.setName("p1");
        p.setOwner(o);
        em.persist(p);
        Parent p2 = new Parent();
        p2.setId(2L);
        p2.setName("p2");
        em.persist(p2);
        p.setChildren(new java.util.ArrayList<>());
        for (long i = 11; i <= 12; i++) {
            Child c = new Child();
            c.setId(i);
            c.setName("c" + i);
            c.setParent(p);
            p.getChildren().add(c);
            em.persist(c);
        }
    }

    @Transactional(readOnly = true)
    public Parent plain(long id) {
        return em.find(Parent.class, id);
    }

    @Transactional
    public Parent plainRw(long id) {
        return em.find(Parent.class, id);
    }

    @Transactional(readOnly = true)
    public Parent withChildren(long id) {
        Parent p = em.find(Parent.class, id);
        p.getChildren().size();
        return p;
    }

    @Transactional(readOnly = true)
    public Parent withOwner(long id) {
        Parent p = em.find(Parent.class, id);
        p.getOwner().getName();
        return p;
    }

    @Transactional(readOnly = true)
    public List<Parent> all() {
        return em.createQuery("select p from Parent p order by p.id", Parent.class).getResultList();
    }

    @Transactional(readOnly = true)
    public Child child(long id) {
        return em.find(Child.class, id);
    }

    @Transactional(readOnly = true)
    public List<String> parentNamesByChild() {
        return new java.util.ArrayList<>(em.createQuery(
                "select distinct p.name from Parent p left join p.children c order by c.name desc", String.class).getResultList());
    }

    @Transactional(readOnly = true)
    public List<Long> ownedByOwnerName() {
        List<Long> ids = new java.util.ArrayList<>();
        for (Parent p : em.createQuery("select distinct p from Parent p join p.owner o order by o.name", Parent.class)
                .getResultList()) {
            ids.add(p.getId());
        }
        return ids;
    }

    @Transactional
    public void touch() {
        em.find(Owner.class, 1L);
    }

    @Transactional(readOnly = true)
    public String name(long id) {
        return em.find(Parent.class, id).getName();
    }

    @Transactional
    public void rename(long id, String name) {
        em.find(Parent.class, id).setName(name);
    }
}
