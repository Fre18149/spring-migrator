package com.acme.legacy;

import java.time.LocalDate;
import javax.persistence.Entity;
import javax.persistence.Id;

@Entity
public class Holiday {
    @Id
    private Long id;
    private LocalDate observed;
    private Integer weight;

    public Long getId() {
        return id;
    }

    public void setId(Long id) {
        this.id = id;
    }

    public LocalDate getObserved() {
        return observed;
    }

    public void setObserved(LocalDate observed) {
        this.observed = observed;
    }

    public Integer getWeight() {
        return weight;
    }

    public void setWeight(Integer weight) {
        this.weight = weight;
    }
}
