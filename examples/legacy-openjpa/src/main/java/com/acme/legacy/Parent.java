package com.acme.legacy;

import java.util.List;
import javax.persistence.Entity;
import javax.persistence.FetchType;
import javax.persistence.Id;
import javax.persistence.ManyToOne;
import javax.persistence.OneToMany;
import javax.persistence.Transient;

@Entity
public class Parent {
    @Id
    private Long id;
    private String name;
    @OneToMany(mappedBy = "parent")
    private List<Child> children;
    @ManyToOne(fetch = FetchType.LAZY)
    private Owner owner;
    @Transient
    private String note;

    public Long getId() { return id; }
    public void setId(Long id) { this.id = id; }
    public String getName() { return name; }
    public void setName(String name) { this.name = name; }
    public List<Child> getChildren() { return children; }
    public void setChildren(List<Child> children) { this.children = children; }
    public Owner getOwner() { return owner; }
    public void setOwner(Owner owner) { this.owner = owner; }
    public String getNote() { return "note-" + name; }
}
