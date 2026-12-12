package com.acme.legacy;

/** a DTO that holds an entity: the entity is serialized as part of it */
public class Kid {
    private final String label;
    private final Child child;

    public Kid(String label, Child child) {
        this.label = label;
        this.child = child;
    }

    public String getLabel() { return label; }
    public Child getChild() { return child; }
}
