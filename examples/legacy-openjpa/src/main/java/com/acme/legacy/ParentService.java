package com.acme.legacy;

import java.time.LocalDate;
import java.util.ArrayList;
import java.util.Date;
import java.util.HashSet;
import java.util.List;
import javax.persistence.EntityManager;
import javax.persistence.PersistenceContext;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.PageRequest;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class ParentService {
    @PersistenceContext
    private EntityManager em;
    private final HolidayRepository holidays;
    private final ParentRepository parents;

    public ParentService(HolidayRepository holidays, ParentRepository parents) {
        this.holidays = holidays;
        this.parents = parents;
    }

    @Transactional
    public void init() {
        if (em.find(Owner.class, 1L) != null) {
            return;
        }
        for (long i = 1; i <= 2; i++) {
            Holiday h = new Holiday();
            h.setId(i);
            h.setObserved(LocalDate.of(2024, 12, 23 + (int) i));
            h.setWeight((int) i);
            em.persist(h);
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

    @Transactional(readOnly = true)
    public String holidays(Date day) {
        List<String> out = new ArrayList<>();
        out.add(String.valueOf(em.createQuery("select count(h) from Holiday h where h.observed <= :day and h.id >= :min", Long.class)
                .setParameter("day", day)
                .setParameter("min", 1)
                .getSingleResult()));
        out.add(String.valueOf(holidays.findByObservedBefore(day).size()));
        out.add(String.valueOf(holidays.onDay(day, 2L).size()));
        return String.join(",", out);
    }

    @Transactional(readOnly = true)
    public String averages() {
        Integer two = (Integer) em.createQuery("select avg(h.weight) from Holiday h where h.weight = 2").getSingleResult();
        int sum = 0;
        for (Object row : em.createQuery("select h.observed, avg(h.weight) from Holiday h group by h.observed order by h.observed")
                .getResultList()) {
            sum += (Integer) ((Object[]) row)[1];
        }
        return two + "," + sum + "," + holidays.averageWeight();
    }

    @Transactional(readOnly = true)
    public String fetchJoins() {
        // distinct parents: whether OpenJPA repeats a parent per child row depends on its configuration (enhancement,
        // DataCache); Hibernate 5.6 repeats it, Hibernate 6+ does not - this app only needs the parents
        int withChildren = new HashSet<>(em.createQuery("select p from Parent p join fetch p.children order by p.name", Parent.class)
                .getResultList()).size();
        Long all = (Long) em.createQuery("select count(p) from Parent p left join fetch p.children").getSingleResult();
        int listed = new HashSet<>(parents.allWithChildren()).size();
        Page<Parent> page = parents.pageWithChildren(PageRequest.of(0, 1));
        return withChildren + "," + all + "," + listed + "," + page.getContent().size() + "/" + page.getTotalElements();
    }

    @Transactional
    public int renameChildren(String parent) {
        return em.createQuery("update Child c set c.name = c.name where c.parent.name = :n").setParameter("n", parent)
                .executeUpdate();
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
